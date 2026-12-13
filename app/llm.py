"""Replaceable AI provider. The rest of the product calls `extract()` and never a vendor SDK directly.

* anthropic         - Claude through the official SDK with structured outputs (schema-constrained JSON).
* openai-compatible - any private / self-hosted endpoint speaking /v1/chat/completions (Ollama, vLLM, LM Studio,
                      TGI, Azure OpenAI ...) for companies that cannot send data to a public AI service.

Whatever the provider, output is validated against the Pydantic schema here. Anything that does not fit is
retried, and after the last attempt it is thrown away, never saved.
"""
import json
from dataclasses import dataclass

import httpx
from pydantic import BaseModel, ValidationError

from .config import settings
from .db import run

_anthropic = None


@dataclass
class Usage:
    input: int = 0
    output: int = 0

    @property
    def cost(self) -> float:
        return (self.input * settings.llm_input_price + self.output * settings.llm_output_price) / 1e6


class ExtractionFailed(RuntimeError):
    pass


async def _anthropic_call(system: str, user: str, schema: type[BaseModel]):
    global _anthropic
    if _anthropic is None:
        import anthropic
        _anthropic = anthropic.AsyncAnthropic()
    res = await _anthropic.beta.messages.parse(
        model=settings.llm_model,
        max_tokens=16000,
        system=system,
        messages=[{"role": "user", "content": user}],
        output_format=schema,
        output_config={"effort": settings.llm_effort},
        # if a safety classifier declines, the API re-runs the request on a suitable fallback model in the same call
        betas=["server-side-fallback-2026-07-01"],
        fallbacks="default",
    )
    u = res.usage
    usage = Usage((u.input_tokens or 0) + (u.cache_read_input_tokens or 0) + (u.cache_creation_input_tokens or 0),
                  u.output_tokens or 0)
    if res.stop_reason == "refusal":
        return None, usage, res.model, "model declined the request"
    if res.stop_reason == "max_tokens":
        return None, usage, res.model, "output truncated (max_tokens)"
    return res.parsed_output, usage, res.model, None


async def _openai_compatible_call(system: str, user: str, schema: type[BaseModel]):
    headers = {"Authorization": f"Bearer {settings.llm_api_key}"} if settings.llm_api_key else {}
    async with httpx.AsyncClient(timeout=600) as h:
        r = await h.post(f"{settings.llm_base_url.rstrip('/')}/chat/completions", headers=headers, json={
            "model": settings.llm_model, "temperature": 0,
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
            "response_format": {"type": "json_schema",
                                "json_schema": {"name": "output", "strict": True, "schema": schema.model_json_schema()}},
        })
    j = r.json()
    if r.status_code >= 400:
        raise ExtractionFailed(f"LLM endpoint {r.status_code}: {json.dumps(j)[:300]}")
    usage = Usage(j.get("usage", {}).get("prompt_tokens", 0), j.get("usage", {}).get("completion_tokens", 0))
    try:
        return json.loads(j["choices"][0]["message"]["content"]), usage, settings.llm_model, None
    except (KeyError, ValueError):
        return None, usage, settings.llm_model, "invalid JSON"


PROVIDERS = {"anthropic": _anthropic_call, "openai-compatible": _openai_compatible_call}


async def extract(*, system: str, user: str, schema: type[BaseModel], purpose: str,
                  project_id: int | None = None, meeting_id: int | None = None, retries: int = 2):
    """One structured extraction. Returns (validated model, Usage). Raises ExtractionFailed after retries.
    Every attempt's tokens are recorded so the AI cost of each meeting and project is visible."""
    call = PROVIDERS.get(settings.llm_provider)
    if not call:
        raise ExtractionFailed(f"Unknown LLM_PROVIDER {settings.llm_provider}")
    total, model, last_err = Usage(), settings.llm_model, "unknown"
    for attempt in range(1, retries + 2):
        try:
            data, usage, model, err = await call(system, user, schema)
            total.input += usage.input
            total.output += usage.output
            if err:
                last_err = err
                continue
            try:
                result = data if isinstance(data, schema) else schema.model_validate(data)
            except ValidationError as e:
                last_err = f"schema validation failed: {str(e)[:300]}"
                continue
            _record(project_id, meeting_id, purpose, model, total, attempt, True)
            return result, total
        except ExtractionFailed:
            raise
        except Exception as e:  # noqa: BLE001 - network / API errors count as a failed attempt
            last_err = f"{type(e).__name__}: {e}"
    _record(project_id, meeting_id, purpose, model, total, retries + 1, False)
    raise ExtractionFailed(f"AI output rejected after {retries + 1} attempts: {last_err}")


def _record(project_id, meeting_id, purpose, model, usage: Usage, attempts: int, ok: bool):
    run("""INSERT INTO llm_usage(project_id,meeting_id,purpose,provider,model,input_tokens,output_tokens,cost_usd,attempts,ok)
           VALUES (?,?,?,?,?,?,?,?,?,?)""", project_id, meeting_id, purpose, settings.llm_provider, model,
        usage.input, usage.output, usage.cost, attempts, int(ok))
