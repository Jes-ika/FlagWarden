"""Incident diagnosis + culprit selection.

The correlator produces ranked, diff-verified candidates deterministically.
When an LLM is configured, it *selects the culprit* from those candidates
(constrained to their indexes — it cannot invent a target) and writes the
narrative. Any failure — bad JSON, out-of-range index, endpoint down — falls
back to the correlator's top candidate and a deterministic template, so the
safety envelope never depends on the model.
"""

import json
import logging
import re

import httpx

from .correlator import fmt_delta

log = logging.getLogger("flagwarden.reasoner")

SELECT_PROMPT = (
    "You are FlagWarden, an SRE incident copilot. A deterministic correlator has "
    "produced numbered feature-flag change candidates from Flagsmith's version "
    "history. Choose the ONE most likely culprit for the alert.\n"
    "Weigh: temporal proximity to alert onset, production blast radius, change "
    "significance (enabled flips / value edits), and semantic match between the "
    "flag's name/description and the alert context.\n"
    'Respond ONLY with compact JSON: {"selected": <candidate index>, '
    '"reason": "<2-3 factual sentences naming the flag, the evidence, and the '
    'recommended action>"} — no markdown, no extra keys. "selected" MUST be one '
    "of the given indexes. If evidence is weak, still pick the strongest match "
    "and say so explicitly."
)


def _fmt_pct(v) -> str:
    return f"{v}%" if v is not None else "unavailable (Prometheus not reachable)"


def _template_for(candidates, idx, baseline, current) -> str:
    if not candidates:
        return (
            f"Checkout success is {_fmt_pct(current)} vs baseline {_fmt_pct(baseline)}. "
            "No Flagsmith flag or config changes were found in the 20-minute window "
            "before onset — escalate to deploy/infra investigation."
        )
    idx = max(0, min(idx, len(candidates) - 1))
    top = candidates[idx]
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


def _template(alert, candidates, baseline, current) -> str:  # back-compat alias
    return _template_for(candidates, 0, baseline, current)


async def diagnose(alert, candidates, baseline_pct, current_pct, settings) -> dict:
    """Choose the culprit + write the narrative.

    Returns {"selected_index": int, "narrative": str, "selector": "llm"|"fallback"}.
    The selected index is validated against the candidate list; the executor
    additionally re-verifies live state before any write.
    """
    if not candidates:
        return {"selected_index": 0, "narrative": _template_for(candidates, 0, baseline_pct, current_pct),
                "selector": "fallback"}

    if not (settings.llm_api_base and settings.llm_api_key):
        return {"selected_index": 0, "narrative": _template_for(candidates, 0, baseline_pct, current_pct),
                "selector": "fallback"}

    numbered = [
        {
            "index": i,
            "flag": (c.get("record") or {}).get("name"),
            "description": (c.get("record") or {}).get("description") or "",
            "env": (c.get("record") or {}).get("env_name"),
            "correlator_confidence_pct": c.get("confidence"),
            "verdict": c.get("verdict"),
            "seconds_before_onset": c.get("delta_to_onset_sec"),
            "author": c.get("author"),
            "change_details": c.get("change_details"),
        }
        for i, c in enumerate(candidates[:4])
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
        "candidates": numbered,
    }
    try:
        async with httpx.AsyncClient(timeout=30) as client:
            resp = await client.post(
                f"{settings.llm_api_base}/chat/completions",
                headers={"Authorization": f"Bearer {settings.llm_api_key}"},
                json={
                    "model": settings.llm_model,
                    "messages": [
                        {"role": "system", "content": SELECT_PROMPT},
                        {"role": "user", "content": json.dumps(user_payload)},
                    ],
                    "max_tokens": 500,
                    "temperature": 0.2,
                    # glm-4.6-style thinking models: reasoning drains max_tokens
                    # before content is written — disable it for short answers.
                    "thinking": {"type": "disabled"},
                },
            )
            resp.raise_for_status()
            text = resp.json()["choices"][0]["message"]["content"].strip()

        m = re.search(r"\{.*\}", text, re.S)
        if not m:
            raise ValueError("no JSON object in LLM response")
        data = json.loads(m.group(0))
        selected = int(data.get("selected"))
        if not (0 <= selected < len(candidates)):
            raise ValueError(f"selected index {selected} outside candidates")
        reason = str(data.get("reason") or "").strip()
        if len(reason) < 30:
            reason = _template_for(candidates, selected, baseline_pct, current_pct)
        log.info("LLM selected candidate #%s (%s)", selected,
                 candidates[selected]["record"].get("name"))
        return {"selected_index": selected, "narrative": reason, "selector": "llm"}
    except Exception as exc:  # noqa: BLE001
        log.warning("LLM selection failed (%s) — falling back to correlator top candidate", exc)
        return {"selected_index": 0, "narrative": _template_for(candidates, 0, baseline_pct, current_pct),
                "selector": "fallback"}
