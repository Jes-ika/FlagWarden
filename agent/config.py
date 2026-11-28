"""FlagWarden agent configuration (all from environment / .env)."""

import os
from dataclasses import dataclass


@dataclass
class Settings:
    flagsmith_api_url: str      # Management API base, e.g. https://api.flagsmith.com/api/v1
    auth_token: str             # Organisation API token (Management API)
    auth_scheme: str            # Header prefix: "Api-Key" | "Api-Token" | "Token" | "Bearer" | ""
    project_id: int | None      # Optional pin; otherwise first visible project is used
    prom_url: str               # Prometheus base, e.g. http://prometheus:9090
    approval_timeout_sec: int   # HITL gate countdown; auto-reject on expiry
    alert_name: str             # Alertmanager alertname this agent responds to
    llm_api_base: str           # OpenAI-compatible endpoint base (optional)
    llm_api_key: str
    llm_model: str
    slack_webhook_url: str      # Optional Slack incoming webhook (stretch layer)


def load() -> Settings:
    return Settings(
        flagsmith_api_url=os.getenv("FLAGSMITH_API_URL", "https://api.flagsmith.com/api/v1"),
        auth_token=os.getenv("FLAGSMITH_AUTH_TOKEN", "").strip(),
        auth_scheme=os.getenv("FLAGSMITH_AUTH_SCHEME", "Api-Key").strip(),
        project_id=int(os.getenv("FLAGSMITH_PROJECT_ID", "0") or 0) or None,
        prom_url=os.getenv("PROM_URL", "http://localhost:9090"),
        approval_timeout_sec=int(os.getenv("APPROVAL_TIMEOUT_SEC", "600")),
        alert_name=os.getenv("ALERT_NAME", "CheckoutErrorRateHigh"),
        llm_api_base=os.getenv("LLM_API_BASE", "").strip().rstrip("/"),
        llm_api_key=os.getenv("LLM_API_KEY", "").strip(),
        llm_model=os.getenv("LLM_MODEL", "gpt-4o-mini"),
        slack_webhook_url=os.getenv("SLACK_WEBHOOK_URL", "").strip(),
    )
