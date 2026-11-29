"""FlagWarden agent — FastAPI app.

  POST /webhooks/alertmanager   Alertmanager webhook (firing/resolved)
  GET  /api/state               full incident state (console polls this)
  POST /api/decision            human decision: {decision: approve|reject}
  GET  /                        approval console (static)
"""

import asyncio
import logging
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from . import prom, slack
from .changes import build_change_events, version_diff
from .config import load
from .correlator import attach_version_diffs, score_candidates
from .executor import run_kill_switch
from .flagsmith_api import FlagsmithAdmin, FlagsmithAPIError
from .hitl import TERMINAL, STATE_AWAITING, STATE_EXECUTING, IncidentStore
from .reasoner import diagnose

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)-22s %(message)s")
log = logging.getLogger("flagwarden")

settings = load()
admin = FlagsmithAdmin(settings.flagsmith_api_url, settings.auth_token, settings.auth_scheme)
store = IncidentStore()

STATIC_DIR = Path(__file__).parent / "static"


@asynccontextmanager
async def lifespan(app: FastAPI):
    log.info("FlagWarden agent up · flagsmith=%s (%s) · prometheus=%s · llm=%s · slack=%s",
             settings.flagsmith_api_url, admin.describe_auth(), settings.prom_url,
             "on" if (settings.llm_api_base and settings.llm_api_key) else "off",
             "on" if settings.slack_webhook_url else "off")
    if not settings.auth_token:
        log.warning("FLAGSMITH_AUTH_TOKEN is empty — analysis will fail on real alerts")
    yield


app = FastAPI(title="FlagWarden Agent", lifespan=lifespan)


class DecisionBody(BaseModel):
    decision: str  # "approve" | "reject"


# ------------------------------------------------------------------ flow
async def incident_flow(alert: dict):
    try:
        await store.analysis_progress("Querying Flagsmith Management API for inventory…")
        projects = await asyncio.to_thread(admin.list_projects)
        if not projects:
            raise FlagsmithAPIError("No projects visible to this API key")
        project = next((p for p in projects if p.get("id") == settings.project_id), projects[0])
        store.project_label = f"{project.get('name')} (#{project.get('id')})"

        envs = await asyncio.to_thread(admin.list_environments, project["id"])
        features = await asyncio.to_thread(admin.list_features, project["id"])

        users_by_id = {}
        try:
            org_pk = await asyncio.to_thread(admin.get_organisation_id)
            if org_pk:
                users_by_id = await asyncio.to_thread(admin.list_org_users, org_pk)
        except Exception as exc:  # noqa: BLE001
            log.info("org users unavailable (%s) — author attribution via ids only", exc)

        await store.analysis_progress(
            f"Inventory: project '{project.get('name')}' · {len(envs)} environments · "
            f"{len(features)} features")

        await store.analysis_progress("Building change history from feature versions…")
        events = await asyncio.to_thread(build_change_events, admin, envs, features, users_by_id)
        await store.analysis_progress(
            f"Change history: {len(events)} version/audit events")

        baseline = await asyncio.to_thread(prom.success_ratio_pct, settings.prom_url, baseline=True)
        current = await asyncio.to_thread(prom.success_ratio_pct, settings.prom_url)
        await store.update(
            baseline_pct=round(baseline, 1) if baseline is not None else None,
            current_pct=round(current, 1) if current is not None else None,
        )

        await store.analysis_progress("Correlating alert onset with flag-change timeline…")
        analysis = score_candidates(alert, events)
        candidates = await asyncio.to_thread(
            attach_version_diffs, analysis["candidates"],
            lambda c: version_diff(admin, c["record"]["env_id"], c["record"]["feature_id"], c),
        )

        # The LLM (when configured) picks the culprit among correlator-vetted
        # candidates; the index is validated and the executor re-verifies live
        # state before writing. Without an LLM: correlator's top candidate.
        selection = await diagnose(alert, candidates,
                                   round(baseline, 1) if baseline is not None else None,
                                   round(current, 1) if current is not None else None,
                                   settings)
        sel_idx = selection["selected_index"]
        chosen = candidates[sel_idx]
        chosen["verdict"] = "PRIMARY SUSPECT — revert recommended"
        for j, c in enumerate(candidates):
            if j != sel_idx and c["record"].get("name") == chosen["record"].get("name") \
                    and c["record"].get("env_name") == chosen["record"].get("env_name"):
                c["verdict"] = "same flag — earlier change (superseded by the most recent flip)"

        await store.update(selected_index=sel_idx)
        await store.analysis_ready(candidates, selection["narrative"], analysis["considered_events"])
        await store.analysis_progress(
            f"Culprit selection by {selection['selector']}: "
            f"'{chosen['record']['name']}' (validated against {len(candidates)} "
            f"correlator candidates)")

        await store.open_approval(settings.approval_timeout_sec)
        incident = await store.get()
        asyncio.create_task(_expiry_watch(settings.approval_timeout_sec))
        await slack.post_awaiting(settings, incident)
    except Exception as exc:  # noqa: BLE001
        log.exception("Incident analysis failed")
        await store.fail(str(exc))


async def _expiry_watch(timeout_sec: int):
    await asyncio.sleep(timeout_sec)
    await store.expire_if_pending()


# ------------------------------------------------------------------ routes
@app.post("/webhooks/alertmanager")
async def alertmanager_webhook(payload: dict):
    for alert in payload.get("alerts", []):
        labels = alert.get("labels") or {}
        if labels.get("alertname") != settings.alert_name:
            continue
        status = alert.get("status", "firing")
        if status == "resolved":
            await store.handle_alert_resolved()
            continue
        current = await store.get()
        if current is not None and current.state not in TERMINAL:
            continue  # already handling an active incident
        await store.start_incident(alert)
        asyncio.create_task(incident_flow(alert))
    return {"ok": True}


@app.post("/api/decision")
async def decision(body: DecisionBody):
    if body.decision not in ("approve", "reject"):
        raise HTTPException(status_code=400, detail="decision must be approve or reject")
    incident = await store.get()
    if incident is None or incident.state != STATE_AWAITING:
        raise HTTPException(status_code=409, detail="no pending approval gate")

    ok, reason = await store.decide(body.decision)
    if not ok:
        raise HTTPException(status_code=409, detail=reason)
    if body.decision == "approve":
        asyncio.create_task(run_kill_switch(store, admin, settings))
    return {"ok": True, "state": (await store.get()).state}


@app.get("/api/state")
async def state():
    return store.to_public(settings)


@app.get("/api/healthz")
async def healthz():
    return {"ok": True}


@app.get("/")
async def console():
    return FileResponse(STATIC_DIR / "index.html")


app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
