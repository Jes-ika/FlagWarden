# 🛡 FlagWarden

**An AI incident responder that traces production alerts to their feature-flag root cause through Flagsmith's version history — and reverts the bad flag by publishing a new, auditable version, only after a human approves.**

_Submission for Track 2 (AI Agents & Feature Flags) — Toggle Wars: The Flagsmith Experimentation Hackathon._

- **Verified end-to-end on Flagsmith Cloud free tier** (Nov 2026) — v2 feature versioning is enabled by default on new Cloud projects, and FlagWarden's whole reasoning substrate (version history) plus its remediation path (version + publish) work there. All rehearsal incidents in the demo ran against real Flagsmith Cloud with synthetic load; `devtools/mock_flagsmith.py` exists for offline development only.
- **Safety invariants in code, not prose:** the HITL gate is a state machine (`agent/hitl.py` — there is no code path from an alert to a Flagsmith write that doesn't pass `IncidentStore.decide()`), approvals auto-reject on timeout, the executor re-verifies live version state before writing (stale-diagnosis refusal), and the LLM can only *select* among correlator-vetted candidates — never introduce a target.
- **Tests:** `pytest tests/ -q` covers the correlator's decoy-dismissal scoring, the gate's single-use/approve/reject/expire paths, and serializer-shape handling.
- ▶️ **Demo video:** [https://youtu.be/aufBXHBb2LA](https://youtu.be/aufBXHBb2LA) — a real incident: alert → Flagsmith version-history correlation → GLM diagnosis with decoy dismissal → human-approved revert via v2 version publish → Prometheus-verified recovery. Storyboard below.

## The problem

Feature flags move fast — and a bad rollout breaks production just like a bad deploy, except the *cause* is invisible in deploy tooling. When checkout starts failing because someone flipped a flag, engineers spend a long, stressful incident bisecting deploys and dashboards while Flagsmith's own version history already contains the answer: *what changed, who changed it, and exactly when.* FlagWarden closes that loop in seconds — with a human still holding the veto.

## Architecture

```
Demo storefront (flag-gated checkout)
   │ checkout_requests_total metrics (5s scrape)
   ▼
Prometheus ──► Alert: CheckoutErrorRateHigh ──► Alertmanager
                                                    │ webhook
                                                    ▼
                            FlagWarden Agent (FastAPI)
                             1. Flagsmith Management API → inventory + feature
                                version history (per env × feature)
                             2. Correlate alert onset ↔ version timeline
                             3. Rank candidates: recency + production blast
                                radius + alert-relevance (flag name/description
                                tokens vs alert payload; zero-overlap = capped)
                             4. LLM selects the culprit among those candidates
                                (validated by index; deterministic fallback)
                             5. Stale-state check: live version must still match
                                the diagnosed version before any write
                                                    │
                            🛑 HITL GATE — Approval Console (auto-reject countdown)
                                                    │ human clicks Approve
                                                    ▼
            Flagsmith v2 versioning: create version (enabled=false) → publish
            → an immutable, attributable revert in the flag's history
                                                    │
            Prometheus verifies recovery → incident RESOLVED with MTTR
```

**HITL guarantee:** `IncidentStore.decide()` is the only bridge between "agent wants to act" and "agent acts". Approve, reject, and timeout are the three exits; an alert that self-resolves before a decision cancels the gate.

## How Flagsmith is load-bearing

| Flagsmith capability | Role in FlagWarden |
|---|---|
| **v2 feature versioning** (`/environments/{id}/features/{fid}/versions/`) | The reasoning substrate *and* the remediation: every version carries `created_at`/`live_from`/`published_by` for the change timeline, and the kill-switch publishes a **new version reverting the flag** — an auditable, immutable revert chain rather than a silent state overwrite. Works on Flagsmith Cloud free tier (verified Nov 2026; v2 is default-on for new Cloud projects). |
| **Audit-log API** (`/projects/{id}/audit/`) | Merged into the change timeline when the plan provides it (Enterprise); the agent degrades gracefully to version history alone. |
| **Environment-scoped feature states** | Culprit analysis + kill-switch target the production environment specifically. |
| **Feature flags & remote config values** | The incident vector (demo: `payment_provider_v2`) — with `enabled` flips *and* value edits distinguishable via version diffs. |
| **Server-side SDK (local evaluation)** | Demo storefront evaluates the flag with 5s propagation. |
| **Management API (REST)** | All writes are Management API calls (CLI and MCP are alternative surfaces to the same endpoints — FlagWarden uses REST for determinism). |

## What the AI actually decides

The correlator is deterministic by design (safety envelope); the LLM is the *decision layer* on top, constrained three ways:

1. **Constrained choice:** it receives the correlator's numbered candidates (with diffs, timing, descriptions) and must return `{"selected": <index>}` — validated to be in range. It cannot invent a flag, an environment, or an action.
2. **Guarded narrative:** its written diagnosis is shown verbatim in the console; a timeout, bad JSON, or an out-of-range index falls back to the correlator's top candidate and a deterministic template. The timeline logs *who* made the call (`Culprit selection by llm/fallback`).
3. **Stale-state refusal:** before any write, the executor re-reads the live version — if the flag moved on since diagnosis (someone else acted), the kill-switch refuses instead of overwriting a blind assumption.

With no LLM key configured, steps 1–2 degrade to the correlator's top candidate and a template: the system is an agent that happens to use a model, not a model that happens to use flags.

## Quickstart

```bash
cp .env.example .env        # then fill keys — see SETUP.md
docker compose up -d --build
python scripts/probe_flagsmith.py   # verify Flagsmith access (day-1 de-risk)
python devtools/traffic_gen.py      # synthetic checkout traffic (~3 req/s)
```

- Storefront: http://localhost:8002 · Approval console: http://localhost:8001 (localhost-bound)
- Grafana: http://localhost:3000 (admin/admin) · Prometheus: http://localhost:9090

**Cause an incident:** toggle `payment_provider_v2` ON in the Flagsmith dashboard (production env) — or `python scripts/ship_bad_change.py --on`. The alert now fires ~30–45s after the flip.

## The 3-minute demo (storyboard)

1. **Healthy:** storefront green, Grafana ~98%, console "All clear".
2. **The bad ship:** dashboard toggle → badge flips to PayV2 → checkouts fail → Grafana craters.
3. **Triage (~30–45s):** alert → incident opens → candidates ranked with exact `enabled`/`value` diffs from version history — including a deliberately toggled decoy (`ui_dark_mode_v2`) shown **"dismissed — not related to this alert's context"** while the checkout flag is selected at high confidence.
4. **The gate:** GLM-written diagnosis, `REVERT PROPOSED: publish vN+1 reverting vN`, countdown ticking.
5. **Human approves →** agent publishes the reverting version → read-back verifies → Grafana recovers → ✅ `INCIDENT RESOLVED — MTTR …` (optionally mirrored to Slack).

## Project layout

```
demo/            storefront (FastAPI, Flagsmith SDK, /metrics)
agent/           the FlagWarden agent
  main.py        webhook, decision API, incident flow
  flagsmith_api.py  Management API client (from official OpenAPI spec; v1+v2 flows)
  changes.py     change-history discovery (versions primary, audit merge)
  correlator.py  alert ↔ version correlation + relevance scoring
  reasoner.py    LLM culprit selection (index-validated) + narrative
  hitl.py        approval state machine (the gate itself)
  executor.py    kill-switch + stale-state guard + recovery verification
  static/        approval console UI
prometheus/ alertmanager/ grafana/   observability stack configs
scripts/         probe_flagsmith · ship_bad_change · (bootstrap)
devtools/        mock Flagsmith API · traffic generator
tests/           pytest: correlator scoring, HITL paths, serializer handling
```

## Security model & honest limitations

- **Console auth:** the approval console and decision API are bound to `127.0.0.1` — they are reachable only on the machine running the demo. Production deployments would sit behind SSO/RBAC (roadmap).
- **Prompt injection:** flag names/descriptions and alert annotations flow into the LLM prompt. Mitigation: the model can only choose among correlator-vetted candidate *indexes* — injected text cannot add targets, and the executor validates live state before writing. It also cannot widen the action: the only implemented remediation is "disable the selected flag".
- **Key scope:** the Management API token is organisation-scoped (Flagsmith's admin key granularity today). Least-privilege scoped write tokens are on the roadmap.
- **Simulated traffic** is intentional (hackathon-legal per rules); the alerting, correlation, and remediation paths are real end-to-end against Flagsmith Cloud.

## Roadmap

- MCP/CLI surface for the same flows (conversational triage; satisfies parity with the REST path used today)
- OTel trace joins: service↔flag dependency graph learned across incidents
- SSO/RBAC on the console; Slack interactive *buttons* for approval
- Progressive canary re-enable (25→50→100%) with guardrail metrics

## Notes for judges

- All rehearsal incidents were executed against **real Flagsmith Cloud** (free tier) — the git history of this repo's development ran: first incident MTTR 2m11s, then 1m32s, then 1m25s with the decoy flag explicitly dismissed at 50% while the checkout flag ranked 97%.
- With no LLM key configured, diagnosis falls back to a deterministic template — the agent works offline by design (`pytest tests/ -q` verifies the safety paths).
- Flagsmith Cloud free tier is sufficient: no self-hosting required.
