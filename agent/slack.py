"""Optional Slack notifications (incoming webhook — stretch layer).

The authoritative HITL gate is the FlagWarden console; Slack mirrors the
incident so on-call sees it where they already live.
"""

import logging

import httpx

log = logging.getLogger("flagwarden.slack")


async def _post(webhook_url: str, text: str) -> None:
    if not webhook_url:
        return
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            resp = await client.post(webhook_url, json={"text": text})
            resp.raise_for_status()
    except Exception as exc:  # noqa: BLE001
        log.warning("Slack post failed: %s", exc)


async def post_awaiting(settings, incident) -> None:
    if not settings.slack_webhook_url or incident is None:
        return
    top = incident.candidates[0] if incident.candidates else None
    culprit = (
        f"'{top['record']['name']}' in {top['record']['env_name']} "
        f"(confidence {top['confidence']}%)"
        if top else "no flag-change candidates found"
    )
    text = (
        f":rotating_light: *{incident.id}* — {(incident.alert.get('labels') or {}).get('alertname')} firing\n"
        f"Likely culprit: {culprit}\n"
        f"*FlagWarden is waiting for human approval* → <http://localhost:8001|approval console> "
        f"(auto-reject in {settings.approval_timeout_sec}s)"
    )
    await _post(settings.slack_webhook_url, text)


async def post_result(settings, incident) -> None:
    if not settings.slack_webhook_url or incident is None:
        return
    if incident.state == "RESOLVED":
        mm, ss = divmod(incident.mttr_sec or 0, 60)
        text = (
            f":white_check_mark: *{incident.id} resolved* — kill-switch executed after human approval. "
            f"MTTR {mm}m{ss:02d}s · recovery {'verified via Prometheus' if incident.recovery_verified else 'not verified'}"
        )
    else:
        text = f":x: *{incident.id} ended as {incident.state}* — no further action taken."
    await _post(settings.slack_webhook_url, text)
