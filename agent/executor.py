"""Kill-switch executor: the only code path that mutates Flagsmith, and it
requires an approved incident (HITL gate) to run. Handles both the classic
feature-state API and v2 feature versioning (create version + publish)."""

import asyncio
import logging
from datetime import datetime, timezone

from . import prom
from .correlator import parse_dt
from .hitl import STATE_FAILED, STATE_RESOLVED
from .slack import post_result

log = logging.getLogger("flagwarden.executor")

RECOVERY_POLL_SEC = 5
RECOVERY_POLLS = 36           # 3 minutes max
RECOVERY_THRESHOLD_PCT = 90.0
CONSECUTIVE_OK = 2


def _fs_id_for_feature(fs_list, feature_id):
    """Env-level featurestates list -> fs id for a feature (handles both the
    int-id and nested-object serializers)."""
    for fs in fs_list:
        feature = fs.get("feature")
        fid = feature.get("id") if isinstance(feature, dict) else feature
        if fid == feature_id:
            return fs.get("id")
    return None


def _enabled_for_feature(fs_list, feature_id):
    for fs in fs_list:
        feature = fs.get("feature")
        fid = feature.get("id") if isinstance(feature, dict) else feature
        if fid == feature_id:
            return bool(fs.get("enabled"))
    return None


async def run_kill_switch(store, admin, settings):
    incident = await store.get()
    if incident is None or incident.state != "EXECUTING":
        return

    if not incident.candidates:
        await store.log("No remediation target found — manual investigation required", "bad")
        await store.update(state=STATE_FAILED, error="no flag-change candidate")
        return

    sel_idx = incident.selected_index if incident.selected_index is not None else 0
    sel_idx = max(0, min(sel_idx, len(incident.candidates) - 1))
    target = incident.candidates[sel_idx]["record"]
    feature_id, env_id, env_api_key = target["feature_id"], target["env_id"], target["env_api_key"]

    # ---- stale-state guard: production must still look like it did at diagnosis
    try:
        fs_list = await asyncio.to_thread(admin.get_featurestates, env_api_key)
        live_uuid = await asyncio.to_thread(admin._live_version_uuid, env_id, feature_id)
        diagnosed_uuid = incident.candidates[sel_idx].get("version_uuid")
        still_enabled = _enabled_for_feature(fs_list, feature_id)
        if live_uuid and diagnosed_uuid and live_uuid != diagnosed_uuid:
            await store.log(
                f"State changed since diagnosis (live version {str(live_uuid)[:8]}… "
                f"≠ diagnosed {str(diagnosed_uuid)[:8]}…) — refusing stale kill-switch", "bad")
            await store.update(state=STATE_FAILED,
                               error="stale diagnosis: flag state moved on since approval")
            return
        if still_enabled is False:
            await store.log(
                "Flag is already disabled — someone mitigated it during the approval "
                "window. No write needed.", "good")
            await store.update(state=STATE_RESOLVED,
                               resolved_at=datetime.now(timezone.utc).isoformat(),
                               recovery_verified=False)
            await store.log("Resolved without action (already mitigated externally)", "good")
            return
    except Exception as exc:  # noqa: BLE001
        await store.log(f"Pre-write verification failed: {exc}", "warn")  # non-fatal

    await store.log(
        f"Kill-switch: disabling '{target['name']}' in {target['env_name']} "
        f"(feature #{feature_id}) via Flagsmith Management API", "warn")

    try:
        fs_list = await asyncio.to_thread(admin.get_featurestates, env_api_key)
        fs_id_v1 = await asyncio.to_thread(_fs_id_for_feature, fs_list, feature_id)
        mode, result = await asyncio.to_thread(
            admin.set_feature_state, env_id, env_api_key, feature_id, fs_id_v1, False)
    except Exception as exc:  # noqa: BLE001
        await store.log(f"Flagsmith mutation failed: {exc}", "bad")
        await store.update(state=STATE_FAILED, error=str(exc))
        return

    if mode == "v2":
        await store.log(
            f"New feature version published (v{str(result.get('version_uuid'))[:8]}…) — "
            f"'{target['name']}' disabled in {target['env_name']}", "good")
    else:
        await store.log(f"Feature state #{fs_id_v1} disabled — '{target['name']}' off in {target['env_name']}", "good")

    # ---- verify through Flagsmith (SDK-facing read-back)
    try:
        fs_list = await asyncio.to_thread(admin.get_featurestates, env_api_key)
        verified = _enabled_for_feature(fs_list, feature_id) is False
        await store.log(
            "Verified via Flagsmith read-back: enabled=false" if verified
            else "WARNING: read-back still shows enabled=true", "good" if verified else "bad")
    except Exception as exc:  # noqa: BLE001
        await store.log(f"Read-back verification failed: {exc}", "warn")

    # ---- recovery watch via Prometheus
    consecutive, prom_ok, last_ratio = 0, False, None
    unreachable_streak = 0
    await store.log("Watching checkout success rate for recovery…", "info")
    for i in range(RECOVERY_POLLS):
        await asyncio.sleep(RECOVERY_POLL_SEC)
        ratio = await asyncio.to_thread(prom.success_ratio_pct, settings.prom_url)
        if ratio is None:
            unreachable_streak += 1
            if unreachable_streak == 3:
                await store.log("Prometheus unreachable — cannot verify recovery automatically", "warn")
            if unreachable_streak >= 6 and not prom_ok:
                break  # don't hang the demo when Prometheus isn't there at all
            continue
        unreachable_streak = 0
        prom_ok = True
        last_ratio = ratio
        await store.update(current_pct=round(ratio, 1))
        if ratio >= RECOVERY_THRESHOLD_PCT:
            consecutive += 1
            if consecutive >= CONSECUTIVE_OK:
                break
        else:
            consecutive = 0

    resolved_at = datetime.now(timezone.utc)
    onset = parse_dt(incident.started_at)
    mttr_sec = max(0, int((resolved_at - onset).total_seconds()))
    recovered = prom_ok and consecutive >= CONSECUTIVE_OK

    await store.update(
        state=STATE_RESOLVED,
        resolved_at=resolved_at.isoformat(),
        mttr_sec=mttr_sec,
        recovery_verified=recovered,
    )
    if recovered:
        await store.log(
            f"Traffic recovered — success rate {last_ratio:.1f}% for "
            f"{CONSECUTIVE_OK} consecutive checks (verified via Prometheus). "
            f"Incident resolved in {mttr_sec // 60}m{mttr_sec % 60:02d}s", "good")
    elif prom_ok:
        await store.log(
            f"Recovery window elapsed without a clean verification "
            f"(last success rate {last_ratio:.1f}%) — flag is off, monitor closely", "warn")
    else:
        await store.log(
            "Flag disabled; recovery unverifiable because Prometheus was unreachable "
            "during execution", "warn")

    await post_result(settings, incident)
