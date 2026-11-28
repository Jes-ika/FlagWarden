"""Correlate an Alertmanager alert with Flagsmith change history (feature
versions + audit events) and rank candidate culprits by confidence."""

import re
from datetime import datetime, timedelta, timezone

LOOKBACK_MINUTES = 20          # change window before alert onset
GRACE_AFTER_ONSET_MIN = 2      # allow changes right at onset
PROXIMAL_MINUTES = 5           # changes within 5 min of onset score highest

STOPWORDS = {
    "a", "an", "the", "and", "or", "for", "of", "in", "on", "at", "to", "is",
    "are", "be", "than", "more", "with", "this", "that", "above", "below",
}


def parse_dt(value) -> datetime:
    """ISO-8601 -> tz-aware datetime (UTC fallback for naive)."""
    if not value:
        return datetime.now(timezone.utc)
    if isinstance(value, datetime):
        dt = value
    else:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def fmt_delta(seconds: float) -> str:
    seconds = int(abs(seconds))
    if seconds < 60:
        return f"{seconds}s"
    if seconds < 3600:
        return f"{seconds // 60}m{seconds % 60:02d}s"
    return f"{seconds // 3600}h{(seconds % 3600) // 60:02d}m"


def _alert_tokens(alert: dict) -> set:
    text = " ".join(str(v) for v in (alert.get("labels") or {}).values())
    text += " " + " ".join(str(v) for v in (alert.get("annotations") or {}).values())
    toks = {t for t in re.split(r"[^a-z0-9]+", text.lower()) if len(t) > 2}
    return toks - STOPWORDS


def _relevance_tokens(ev: dict) -> set:
    """Flag identity tokens: name + its Flagsmith description."""
    text = (ev.get("feature_name") or "") + " " + (ev.get("feature_description") or "")
    return {t for t in re.split(r"[^a-z0-9]+", text.lower()) if len(t) > 2}


def score_candidates(alert: dict, events: list) -> dict:
    """Rank change events inside the onset window by culprit likelihood.

    Scoring weights *alert relevance* (flag name/description tokens vs. the
    alert payload) alongside recency and blast radius — so a recently-toggled
    but unrelated flag is explicitly discounted instead of winning on
    `max(created_at)`.
    """
    onset = parse_dt((alert.get("startsAt") or "") or None)
    window_start = onset - timedelta(minutes=LOOKBACK_MINUTES)
    window_end = onset + timedelta(minutes=GRACE_AFTER_ONSET_MIN)
    atoks = _alert_tokens(alert)

    candidates, considered = [], 0
    for ev in events:
        ts = parse_dt(ev.get("ts"))
        if not (window_start <= ts <= window_end):
            continue
        considered += 1

        delta_sec = (onset - ts).total_seconds()
        score = 40
        if "prod" in (ev.get("env_name") or "").lower():
            score += 20                                    # blast radius: production
        if 0 <= delta_sec <= PROXIMAL_MINUTES * 60:
            score += 20                                    # proximal to onset
        else:
            score += 10

        hits = len(atoks & _relevance_tokens(ev))
        score += min(25, 8 * hits)                         # alert-relevance
        if hits == 0:
            score = min(score, 45)                         # zero overlap → capped: not related to THIS alert

        candidates.append({
            "ts": ev.get("ts"),
            "delta_to_onset_sec": int(delta_sec),
            "delta_to_onset_human": fmt_delta(delta_sec),
            "author": ev.get("author"),
            "record": {
                "feature_id": ev.get("feature_id"),
                "name": ev.get("feature_name"),
                "description": ev.get("feature_description") or "",
                "env_id": ev.get("env_id"),
                "env_api_key": ev.get("env_api_key"),
                "env_name": ev.get("env_name"),
            },
            "version_uuid": ev.get("version_uuid"),
            "version_index": ev.get("version_index"),
            "previous_version_uuid": ev.get("previous_version_uuid"),
            "source": ev.get("source"),
            "confidence": min(97, score),
            "relevance_hits": hits,
            "change_details": [],
            "inferred": True,
        })

    candidates.sort(key=lambda c: (-c["confidence"], abs(c["delta_to_onset_sec"])))
    return {
        "candidates": candidates[:4],
        "onset": onset.isoformat(),
        "window_start": window_start.isoformat(),
        "considered_events": considered,
    }


def attach_version_diffs(candidates: list, diff_fetch) -> list:
    """Attach exact enabled/value diffs (from version history), re-rank by
    change significance, and label each candidate with a verdict."""
    for c in candidates:
        try:
            details = diff_fetch(c) or []
        except Exception:  # noqa: BLE001
            details = []
        c["change_details"] = details
        c["inferred"] = not details
        if any(d.get("field") == "enabled" for d in details):
            c["confidence"] = min(97, c["confidence"] + 15)
        elif any(d.get("field") == "value" for d in details):
            c["confidence"] = min(97, c["confidence"] + 8)
        # zero alert-relevance is a hard ceiling: a flipped but unrelated flag
        # stays dismissed regardless of recency or environment
        if c.get("relevance_hits") == 0:
            c["confidence"] = min(c["confidence"], 50)

    candidates.sort(key=lambda c: (-c["confidence"], abs(c["delta_to_onset_sec"])))
    for i, c in enumerate(candidates):
        if i == 0 and c["confidence"] >= 75:
            c["verdict"] = "PRIMARY SUSPECT — revert recommended"
        elif i > 0 and c["record"].get("name") == candidates[0]["record"].get("name") \
                and c["record"].get("env_name") == candidates[0]["record"].get("env_name"):
            c["verdict"] = "same flag — earlier change (superseded by the most recent flip)"
        elif c["confidence"] >= 60:
            c["verdict"] = "considered — weak link to this alert"
        else:
            c["verdict"] = "dismissed — not related to this alert's context"
    return candidates
