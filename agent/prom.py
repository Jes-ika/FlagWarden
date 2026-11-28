"""Prometheus query helpers (instant queries only)."""

import logging

import httpx

log = logging.getLogger("flagwarden.prom")

SUCCESS_EXPR = (
    '100 * sum(rate(checkout_requests_total{result="success"}[30s]))'
    " / clamp_min(sum(rate(checkout_requests_total[30s])), 0.0001)"
)
# Best observed success rate over the last 30 min — cold-start-proof (needs
# only a few samples) and crater-proof (max ignores the incident's 0% dip).
BASELINE_EXPR = (
    "max_over_time((" + SUCCESS_EXPR + ")[30m:15s])"
)


def success_ratio_pct(prom_url: str, baseline: bool = False, timeout: float = 4.0):
    """Checkout success rate (%) now, or the pre-incident baseline. None if unavailable."""
    expr = BASELINE_EXPR if baseline else SUCCESS_EXPR
    try:
        resp = httpx.get(
            f"{prom_url.rstrip('/')}/api/v1/query",
            params={"query": expr},
            timeout=timeout,
        )
        resp.raise_for_status()
        data = resp.json().get("data", {}).get("result", [])
        if not data:
            return None
        return float(data[0]["value"][1])
    except Exception as exc:  # noqa: BLE001
        log.debug("prom query failed: %s", exc)
        return None
