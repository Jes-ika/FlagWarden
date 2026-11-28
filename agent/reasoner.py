"""Incident diagnosis narrative.

Uses any OpenAI-compatible chat endpoint when configured (LLM_API_BASE +
LLM_API_KEY + LLM_MODEL — works with OpenAI, GLM, Together, Ollama, …).
Falls back to a deterministic template so the demo never breaks.
"""

import json
import logging

import httpx

from .correlator import fmt_delta

log = logging.getLogger("flagwarden.reasoner")

SYSTEM_PROMPT = (
    "You are FlagWarden, an SRE incident copilot. You receive a production alert "
    "and recent feature-flag audit events from Flagsmith. Write a terse diagnosis "
    "(max 3 sentences) naming the most likely culprit flag, the evidence, and the "
    "recommended action. Be factual; if evidence is weak, say so explicitly. "
    "Plain text only — no markdown, no preamble."
)


def _fmt_pct(v) -> str:
    return f"{v}%" if v is not None else "unavailable (Prometheus not reachable)"


def _template(alert, candidates, baseline, current) -> str:
    if not candidates:
        return (
            f"Checkout success is {_fmt_pct(current)} vs baseline {_fmt_pct(baseline)}. "
            "No Flagsmith flag or config changes were found in the 20-minute window "
            "before onset — escalate to deploy/infra investigation."
        )
    top = candidates[0]
    rec = top["record"]
    details = top.get("change_details") or []
    change = "; ".join(
        f"{d.get('field')}: {d.get('old')} → {d.get('new')}" for d in details
    ) or top.get("log") or "state change"
    return (
        f"Checkout success is {_fmt_pct(current)} vs baseline {_fmt_pct(baseline)}. "
        f"Most likely cause: Flagsmith flag '{rec['name']}' changed in {rec['env_name']} "
        f"({change}) by {top['author']} {top['delta_to_onset_human']} before the alert "
        f"fired (confidence {top['confidence']}%). Recommended action: disable "
        f"'{rec['name']}' in {rec['env_name']} and verify recovery."
    )


async def diagnose(alert, candidates, baseline_pct, current_pct, settings) -> str:
    if not (settings.llm_api_base and settings.llm_api_key):
        return _template(alert, candidates, baseline_pct, current_pct)

    slim = [
        {
            "flag": (c.get("record") or {}).get("name"),
            "env": (c.get("record") or {}).get("env_name"),
            "confidence_pct": c.get("confidence"),
            "verdict": c.get("verdict"),
            "seconds_before_onset": c.get("delta_to_onset_sec"),
            "author": c.get("author"),
            "audit_log": c.get("log"),
            "change_details": c.get("change_details"),
        }
        for c in candidates[:3]
    ]
    user_payload = {
        "alert": {
            "name": (alert.get("labels") or {}).get("alertname"),
            "labels": alert.get("labels"),
            "annotations": alert.get("annotations"),
            "started_at": alert.get("startsAt"),
        },
        "checkout_success_baseline_pct": baseline_pct,
        "checkout_success_now_pct": current_pct,
        "flag_change_candidates": slim,
    }
    try:
        async with httpx.AsyncClient(timeout=25) as client:
            resp = await client.post(
                f"{settings.llm_api_base}/chat/completions",
                headers={"Authorization": f"Bearer {settings.llm_api_key}"},
                json={
                    "model": settings.llm_model,
                    "messages": [
                        {"role": "system", "content": SYSTEM_PROMPT},
                        {"role": "user", "content": json.dumps(user_payload)},
                    ],
                    "max_tokens": 500,
                    "temperature": 0.2,
                    # glm-4.6-style thinking models: short factual answers don't
                    # need a reasoning budget, and reasoning can drain max_tokens
                    # before any content is written.
                    "thinking": {"type": "disabled"},
                },
            )
            resp.raise_for_status()
            text = resp.json()["choices"][0]["message"]["content"].strip()
            return text or _template(alert, candidates, baseline_pct, current_pct)
    except Exception as exc:  # noqa: BLE001
        log.warning("LLM diagnosis failed (%s) — using deterministic template", exc)
        return _template(alert, candidates, baseline_pct, current_pct)
