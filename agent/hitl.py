"""Human-in-the-loop incident state machine.

States: ANALYZING → AWAITING_APPROVAL → EXECUTING → RESOLVED
                       ↘ REJECTED / EXPIRED            ↘ FAILED

The approval gate is enforced here: there is no code path from an alert to a
Flagsmith write without a human decision landing through `decide()`.
"""

import asyncio
import time
import uuid
from dataclasses import dataclass, field

from .correlator import parse_dt

STATE_ANALYZING = "ANALYZING"
STATE_AWAITING = "AWAITING_APPROVAL"
STATE_EXECUTING = "EXECUTING"
STATE_RESOLVED = "RESOLVED"
STATE_REJECTED = "REJECTED"
STATE_EXPIRED = "EXPIRED"
STATE_FAILED = "FAILED"
TERMINAL = {STATE_RESOLVED, STATE_REJECTED, STATE_EXPIRED, STATE_FAILED}

MAX_TIMELINE = 300


def _now_iso() -> str:
    return parse_dt(None).isoformat()


def _entry(msg: str, level: str = "info") -> dict:
    return {"ts": _now_iso(), "msg": msg, "level": level}


@dataclass
class Incident:
    id: str
    alert: dict
    started_at: str
    state: str = STATE_ANALYZING
    candidates: list = field(default_factory=list)
    diagnosis: str = ""
    baseline_pct: float | None = None
    current_pct: float | None = None
    decision: str | None = None          # approve | reject | expired
    decided_at: str | None = None
    selected_index: int | None = None    # culprit chosen (LLM or fallback), validated
    resolved_at: str | None = None
    mttr_sec: int | None = None
    recovery_verified: bool = False
    error: str | None = None
    deadline_epoch: float | None = None
    timeline: list = field(default_factory=list)


class IncidentStore:
    def __init__(self):
        self._lock = asyncio.Lock()
        self._incident: Incident | None = None
        self.project_label: str | None = None

    # ------------------------------------------------------------ lifecycle
    async def start_incident(self, alert: dict) -> Incident:
        async with self._lock:
            if self._incident and self._incident.state not in TERMINAL:
                return self._incident
            self._incident = Incident(
                id=f"INC-{uuid.uuid4().hex[:8].upper()}",
                alert=alert,
                started_at=(alert.get("startsAt") or _now_iso()),
            )
            self._incident.timeline.append(_entry(
                "Incident opened from Alertmanager webhook", "warn"))
            return self._incident

    async def get(self) -> Incident | None:
        return self._incident

    async def update(self, **kw):
        async with self._lock:
            if self._incident is None:
                return
            for k, v in kw.items():
                setattr(self._incident, k, v)

    async def log(self, msg: str, level: str = "info"):
        async with self._lock:
            if self._incident is None:
                return
            self._incident.timeline.append(_entry(msg, level))
            if len(self._incident.timeline) > MAX_TIMELINE:
                del self._incident.timeline[:-MAX_TIMELINE]

    # ------------------------------------------------------------ analysis
    async def analysis_ready(self, candidates, diagnosis, considered_events):
        async with self._lock:
            inc = self._incident
            if inc is None or inc.state != STATE_ANALYZING:
                return
            inc.candidates = candidates
            inc.diagnosis = diagnosis
            inc.timeline.append(_entry(
                f"Audit correlation complete — {considered_events} events in window, "
                f"{len(candidates)} flag-change candidate(s)", "info"))

    async def analysis_progress(self, msg: str, level: str = "info"):
        await self.log(msg, level)

    async def fail(self, error: str):
        async with self._lock:
            inc = self._incident
            if inc is None or inc.state in TERMINAL:
                return
            inc.state = STATE_FAILED
            inc.error = error
            inc.timeline.append(_entry(f"Analysis failed: {error}", "bad"))

    # ------------------------------------------------------------ approval gate
    async def open_approval(self, timeout_sec: int):
        async with self._lock:
            inc = self._incident
            if inc is None or inc.state != STATE_ANALYZING:
                return
            inc.state = STATE_AWAITING
            inc.deadline_epoch = time.time() + timeout_sec
            inc.timeline.append(_entry(
                f"HITL gate open — auto-reject in {timeout_sec}s if no human decision", "warn"))

    async def decide(self, decision: str) -> tuple[bool, str]:
        async with self._lock:
            inc = self._incident
            if inc is None:
                return False, "no active incident"
            if inc.state != STATE_AWAITING:
                return False, f"incident is {inc.state}, not awaiting approval"
            inc.decision = decision
            inc.decided_at = _now_iso()
            if decision == "approve":
                inc.state = STATE_EXECUTING
                inc.timeline.append(_entry("Human approved kill-switch — executing via Flagsmith API", "good"))
            else:
                inc.state = STATE_REJECTED
                inc.timeline.append(_entry("Human rejected the proposed action — no changes made", "bad"))
            return True, ""

    async def expire_if_pending(self):
        async with self._lock:
            inc = self._incident
            if inc is None or inc.state != STATE_AWAITING:
                return
            inc.decision = "expired"
            inc.decided_at = _now_iso()
            inc.state = STATE_EXPIRED
            inc.timeline.append(_entry(
                "Approval window expired with no human decision — auto-rejected (fail-safe)", "bad"))

    async def handle_alert_resolved(self):
        async with self._lock:
            inc = self._incident
            if inc is None:
                return
            if inc.state == STATE_AWAITING:
                inc.decision = "expired"
                inc.decided_at = _now_iso()
                inc.state = STATE_EXPIRED
                inc.timeline.append(_entry(
                    "Alert self-resolved before a human decided — gate closed, no action taken", "info"))
            elif inc.state == STATE_EXECUTING:
                inc.timeline.append(_entry(
                    "Alertmanager reports the alert resolved (post-mitigation)", "info"))

    # ------------------------------------------------------------ public view
    def to_public(self, settings) -> dict:
        meta = {
            "now_epoch": time.time(),
            "project": self.project_label,
            "alert_name": settings.alert_name,
            "approval_timeout_sec": settings.approval_timeout_sec,
            "llm_enabled": bool(settings.llm_api_base and settings.llm_api_key),
            "flagsmith_configured": bool(settings.auth_token),
            "links": {
                "grafana": "http://localhost:3000",
                "prometheus": "http://localhost:9090",
                "storefront": "http://localhost:8002",
                "flagsmith": "https://app.flagsmith.com",
            },
        }
        inc = self._incident
        if inc is None:
            return {"meta": meta, "incident": None}
        return {
            "meta": meta,
            "incident": {
                "id": inc.id,
                "state": inc.state,
                "alert_name": (inc.alert.get("labels") or {}).get("alertname", ""),
                "alert_payload": inc.alert,
                "severity": (inc.alert.get("labels") or {}).get("severity", ""),
                "service": (inc.alert.get("labels") or {}).get("service", ""),
                "started_at": inc.started_at,
                "baseline_pct": inc.baseline_pct,
                "current_pct": inc.current_pct,
                "diagnosis": inc.diagnosis,
                "candidates": inc.candidates,
                "decision": inc.decision,
                "decided_at": inc.decided_at,
                "selected_index": inc.selected_index,
                "resolved_at": inc.resolved_at,
                "mttr_sec": inc.mttr_sec,
                "recovery_verified": inc.recovery_verified,
                "error": inc.error,
                "deadline_epoch": inc.deadline_epoch,
                "countdown_sec": max(0.0, (inc.deadline_epoch - time.time())) if inc.deadline_epoch else None,
                "timeline": inc.timeline,
            },
        }
