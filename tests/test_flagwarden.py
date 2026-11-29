"""Safety-critical unit tests: correlator scoring, the HITL state machine,
and executor helpers. Run:  pytest tests/ -q   (from the repo root)"""

import asyncio
from datetime import datetime, timedelta, timezone

import pytest

from agent.correlator import attach_version_diffs, score_candidates
from agent.executor import _enabled_for_feature, _fs_id_for_feature
from agent.hitl import (IncidentStore, STATE_AWAITING, STATE_EXECUTING,
                        STATE_EXPIRED, STATE_REJECTED)


def _alert(starts_at):
    return {
        "labels": {"alertname": "CheckoutErrorRateHigh", "severity": "critical",
                   "service": "checkout", "env": "production"},
        "annotations": {"summary": "Checkout error rate above 50%",
                        "description": "Payment checkout failures elevated for 30s."},
        "startsAt": starts_at,
    }


def _event(feature_name, description, minutes_before_onset, env_name="Production",
           version_uuid="u1", prev_uuid=None, ts=None):
    onset = datetime(2026, 11, 29, 12, 0, tzinfo=timezone.utc)
    ts = ts or (onset - timedelta(minutes=minutes_before_onset)).isoformat()
    return {
        "ts": ts, "env_id": 1, "env_api_key": "k", "env_name": env_name,
        "feature_id": 1, "feature_name": feature_name,
        "feature_description": description, "author": "dev@x.io",
        "version_uuid": version_uuid, "previous_version_uuid": prev_uuid,
        "source": "versions",
    }


# ---------------------------------------------------------------- correlator
def test_culprit_outranks_recent_irrelevant_decoy():
    """A decoy flipped right before onset must NOT win on recency."""
    onset = "2026-11-29T12:00:00+00:00"
    events = [
        _event("ui_dark_mode_v2", "Dark mode theme for the marketing site", 1.0,
               version_uuid="decoy"),
        _event("payment_provider_v2",
               "New payment provider (PayV2 gateway) — rollout flag for the checkout service",
               0.9, version_uuid="culprit"),
    ]
    out = score_candidates(_alert(onset), events)
    cands = attach_version_diffs(out["candidates"], lambda c: [
        {"field": "enabled", "old": False, "new": True}])
    top = cands[0]
    decoy = next(c for c in cands if c["record"]["name"] == "ui_dark_mode_v2")
    assert top["record"]["name"] == "payment_provider_v2"
    assert decoy["confidence"] <= 50            # zero-overlap hard ceiling
    assert "dismissed" in decoy["verdict"]


def test_zero_overlap_flag_cannot_exceed_50_even_with_flip_bonus():
    onset = "2026-11-29T12:00:00+00:00"
    events = [_event("totally_unrelated_thing", "no context match at all", 0.5,
                     version_uuid="x")]
    out = score_candidates(_alert(onset), events)
    cands = attach_version_diffs(out["candidates"], lambda c: [
        {"field": "enabled", "old": False, "new": True}])
    assert cands and cands[0]["confidence"] <= 50


def test_events_outside_window_are_ignored():
    onset = "2026-11-29T12:00:00+00:00"
    events = [_event("payment_provider_v2", "checkout payments", 45)]  # 45 min old
    out = score_candidates(_alert(onset), events)
    assert out["considered_events"] == 0
    assert out["candidates"] == []


def test_selected_index_is_respected_by_verdict_marking():
    """Verdicts are set by main.py relative to the selected index; the correlator
    must not hard-code candidate 0 as primary."""
    onset = "2026-11-29T12:00:00+00:00"
    events = [_event("a_flag", "aa", 1.0), _event("b_flag", "bb checkout payment", 1.1)]
    out = score_candidates(_alert(onset), events)
    cands = attach_version_diffs(out["candidates"], lambda c: [])
    assert all("PRIMARY SUSPECT" not in (c.get("verdict") or "") for c in cands)


# ---------------------------------------------------------------- executor helpers
def test_fs_helpers_handle_both_serializer_shapes():
    int_form = [{"id": 7, "feature": 307436, "enabled": True}]
    dict_form = [{"id": 8, "feature": {"id": 307436, "name": "x"}, "enabled": False}]
    assert _fs_id_for_feature(int_form, 307436) == 7
    assert _fs_id_for_feature(dict_form, 307436) == 8
    assert _fs_id_for_feature([], 1) is None
    assert _enabled_for_feature(dict_form, 307436) is False


# ---------------------------------------------------------------- HITL state machine
def _fresh_store_with_alert():
    s = IncidentStore()
    asyncio.run(s.start_incident(_alert("2026-11-29T12:00:00+00:00")))
    return s


def test_gate_blocks_writes_until_human_decides():
    s = _fresh_store_with_alert()
    asyncio.run(s.analysis_ready([{"record": {}}], "diag", 3))
    asyncio.run(s.open_approval(600))
    inc = asyncio.run(s.get())
    assert inc.state == STATE_AWAITING

    ok, _ = asyncio.run(s.decide("approve"))
    assert ok
    inc = asyncio.run(s.get())
    assert inc.state == STATE_EXECUTING and inc.decision == "approve"

    # a second decision must be refused — gate is single-use
    ok2, _ = asyncio.run(s.decide("approve"))
    assert ok2 is False


def test_reject_makes_no_write_state():
    s = _fresh_store_with_alert()
    asyncio.run(s.analysis_ready([{"record": {}}], "diag", 1))
    asyncio.run(s.open_approval(600))
    asyncio.run(s.decide("reject"))
    assert asyncio.run(s.get()).state == STATE_REJECTED


def test_timeout_auto_rejects():
    s = _fresh_store_with_alert()
    asyncio.run(s.analysis_ready([{"record": {}}], "diag", 1))
    asyncio.run(s.open_approval(600))
    asyncio.run(s.expire_if_pending())
    inc = asyncio.run(s.get())
    assert inc.state == STATE_EXPIRED and inc.decision == "expired"


def test_decision_refused_when_not_awaiting():
    s = _fresh_store_with_alert()  # still ANALYZING — gate not open
    ok, reason = asyncio.run(s.decide("approve"))
    assert ok is False and "not awaiting" in reason


def test_alert_self_resolve_cancels_pending_gate():
    s = _fresh_store_with_alert()
    asyncio.run(s.analysis_ready([{"record": {}}], "diag", 1))
    asyncio.run(s.open_approval(600))
    asyncio.run(s.handle_alert_resolved())
    assert asyncio.run(s.get()).state == STATE_EXPIRED


def test_selected_index_is_stored_and_published():
    s = _fresh_store_with_alert()
    asyncio.run(s.update(selected_index=2))
    cfg = type("C", (), {"alert_name": "x", "approval_timeout_sec": 10,
                         "llm_api_base": "", "llm_api_key": "", "auth_token": ""})()
    pub = s.to_public(cfg)
    assert pub["incident"]["selected_index"] == 2
