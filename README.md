# 🛡 FlagWarden

**An AI incident responder that traces production alerts to their feature-flag root cause via Flagsmith's audit trail, then executes a human-approved kill-switch flip.**

_Submission for Track 2 (AI Agents & Feature Flags) — Toggle Wars: The Flagsmith Experimentation Hackathon._

## The problem

A large share of production incidents aren't bad deploys — they're bad rollouts: a flag flipped to 100%, a remote config fat-fingered, a leftover override. SRE doctrine says *"when in doubt, turn off the flag"* — but on-call engineers spend 20–40 minutes bisecting deploys when the real cause was a flag change minutes earlier. FlagWarden shortens that to minutes: alert in, audit-trail correlation, evidence-based diagnosis, one human approval, flag off, recovery verified.

## Architecture

```
Demo storefront (flag-gated checkout)
   │ checkout_requests_total metrics (5s scrape)
   ▼
Prometheus ──► Alert: CheckoutErrorRateHigh ──► Alertmanager
                                                    │ webhook
                                                    ▼
                            FlagWarden Agent (FastAPI + LLM, optional)
                             1. Flagsmith Management API → inventory + audit trail
                             2. Correlate alert onset ↔ flag-change timeline
                             3. Rank culprits (confidence %) + blast radius
                             4. LLM diagnosis narrative (deterministic fallback)
                                                    │
                            ┌───────────────────────┘
                            ▼
            🛑 HITL GATE — Approval Console (auto-reject countdown)
                            │ human clicks APPROVE
                            ▼
            Flagsmith Management API: PATCH featurestate enabled=false
                            │
            Prometheus verifies recovery → MTTR recorded
```

**HITL guarantee:** there is no code path from an alert to a Flagsmith write that doesn't pass through `IncidentStore.decide()` — the gate lives in the agent's state machine, not in the UI.

## How Flagsmith is load-bearing

| Flagsmith capability | Role in FlagWarden |
|---|---|
| **Feature version history** (`/environments/{id}/features/{fid}/versions/`) | The reasoning substrate: every version carries `created_at` / `live_from` / `published_by` / ordering for exact `enabled`/`value` diffs against the predecessor — available on every tier, incl. Flagsmith Cloud free |
| **Audit-log API** (`/projects/{id}/audit/`) | Merged into the change timeline when the plan provides it (Enterprise); agent degrades gracefully when empty |
| **v2 feature versioning** (create version + publish) | The remediation action itself: the agent publishes a new version reverting the culprit flag — an auditable, immutable version chain |
| **Environment-scoped feature states** | Culprit analysis + kill-switch target the production environment specifically |
| **Feature flags & remote config values** | The incident vector (demo: `payment_provider_v2`) |
| **Server-side SDK (local evaluation)** | Demo storefront evaluates the flag with 5s propagation |

The Management API surface was implemented from Flagsmith's official OpenAPI spec; the same flows are reachable via the Flagsmith MCP server for conversational operation.

## Quickstart

```bash
cp .env.example .env        # then fill keys — see SETUP.md
docker compose up -d --build
python scripts/probe_flagsmith.py   # verify Flagsmith access (day-1 de-risk)
python devtools/traffic_gen.py      # synthetic checkout traffic
```

- Storefront: http://localhost:8002 · Approval console: http://localhost:8001
- Grafana: http://localhost:3000 (admin/admin) · Prometheus: http://localhost:9090

**Cause an incident:** toggle `payment_provider_v2` ON in the Flagsmith dashboard (production env) — or `python scripts/ship_bad_change.py --on`. Within ~90s the alert fires, FlagWarden diagnoses, and the console shows the approval gate.

## The 3-minute demo (video storyboard)

1. **Healthy:** storefront green, Grafana success ~98%, console says "All clear".
2. **The bad ship:** toggle the flag in Flagsmith UI → storefront badge flips to "PayV2" → checkouts start failing → Grafana craters.
3. **Detection:** Alertmanager fires → FlagWarden opens the incident, pulls the audit trail, ranks the culprit with the exact `enabled: false → true` diff, author, and "changed 84s before onset".
4. **The gate:** approval console shows diagnosis + countdown. (Optional: show Slack mirror.)
5. **Human approves →** agent PATCHes the feature state via Flagsmith, read-back verifies, Grafana recovers.
6. **Resolution:** "INCIDENT RESOLVED — MTTR 3m12s · recovery verified via Prometheus".

## Project layout

```
demo/            storefront (FastAPI, Flagsmith SDK, /metrics)
agent/           the FlagWarden agent
  main.py        webhook, decision API, incident flow
  flagsmith_api.py  Management API client (from official OpenAPI spec)
  correlator.py  alert ↔ audit-trail correlation + confidence scoring
  reasoner.py    LLM diagnosis (OpenAI-compatible; deterministic fallback)
  hitl.py        approval state machine (the gate itself)
  executor.py    kill-switch + recovery verification
  static/        approval console UI
prometheus/ alertmanager/ grafana/   observability stack configs
scripts/         probe_flagsmith · ship_bad_change · (bootstrap)
devtools/        mock Flagsmith API · traffic generator
```

## Why this scales

- **Multi-service topology:** correlator becomes a service-graph join (OTel traces × flag evaluations per identity).
- **Approval routing:** console → Slack interactive buttons → PagerDuty/Opsgenie escalation policies.
- **Policy engine:** per-severity auto-remediation (e.g., auto-kill for sev-1 with post-hoc review), RBAC, audit export for SOC2.
- **Learning:** agent accumulates the service ↔ flag dependency map across incidents.

## Notes for judges

- Simulated traffic is intentional (hackathon-legal per rules); the alerting and correlation path is fully real end-to-end.
- With no LLM key configured, diagnosis falls back to a deterministic template — the agent works offline by design.
- Flagsmith Cloud free tier is sufficient: no self-hosting required.
