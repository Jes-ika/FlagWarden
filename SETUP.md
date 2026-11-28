# FlagWarden — Setup & Run

Total time: ~15 minutes (mostly Flagsmith dashboard clicking).

## 1. Flagsmith setup (once)

1. Sign in at [app.flagsmith.com](https://app.flagsmith.com) (free tier is enough).
2. Create a project, e.g. `Nimbus Store`. Two environments exist by default: **Development** and **Production**.
3. Create a feature named exactly `payment_provider_v2` (type: FEATURE / boolean).
4. Get the keys:
   - **Server-side environment key** for *Production* (Environment settings → Server-side environment key)
     → `.env` → `FLAGSMITH_ENV_KEY`
   - **Organisation API token** (Organisation settings → API Keys / Security)
     → `.env` → `FLAGSMITH_AUTH_TOKEN`
5. Leave the flag **disabled** for now.

## 2. Configure & verify

```bash
cd flagwarden
cp .env.example .env      # fill FLAGSMITH_ENV_KEY + FLAGSMITH_AUTH_TOKEN
python scripts/probe_flagsmith.py
```

The probe prints projects, environments, feature states and recent audit entries,
and confirms the auth header scheme. If 401/403 on the default scheme, it tries
`Api-Token`, `Token`, `Bearer` — note which one works and set
`FLAGSMITH_AUTH_SCHEME` accordingly.

## 3. Run

**Option A — everything in Docker (recommended for the demo):**
```bash
docker compose up -d --build
python devtools/traffic_gen.py
```

**Option B — hybrid (infra in Docker, apps on host for fast iteration):**
```bash
docker compose up -d prometheus alertmanager grafana
PROM_CONFIG_FILE=./prometheus/prometheus.host.yml AM_CONFIG_FILE=./alertmanager/alertmanager.host.yml \
docker compose up -d prometheus alertmanager grafana
uvicorn demo.main:app --port 8002        # from demo/ (host port 8000 may be taken by other projects)
uvicorn agent.main:app --port 8001       # from repo root (package import)
python devtools/traffic_gen.py
```

| URL | What |
|---|---|
| http://localhost:8002 | storefront (incident target) |
| http://localhost:8001 | FlagWarden approval console |
| http://localhost:3000 | Grafana dashboard (`admin` / `admin` or set `GRAFANA_PASSWORD`) |
| http://localhost:9090 | Prometheus (check **Status → Targets** if alerts don't fire) |

## 4. Demo run sequence

1. Watch the console (8001) say **All clear**; Grafana success ~98%.
2. Toggle `payment_provider_v2` **ON** in the Flagsmith dashboard for **Production**
   (or `python scripts/ship_bad_change.py --on`).
3. Storefront badge flips to PayV2, checkouts start failing; ~60–90s later the
   Alertmanager alert fires and the incident opens.
4. Read the diagnosis on the console → click **APPROVE KILL-SWITCH**.
5. Watch the agent disable the flag, read-back verify, and Prometheus confirm
   recovery. Banner: `INCIDENT RESOLVED — MTTR …`.

Optional extras: set `LLM_API_BASE`/`LLM_API_KEY`/`LLM_MODEL` for the LLM
diagnosis narrative, and `SLACK_WEBHOOK_URL` to mirror incidents into Slack.

## Troubleshooting

| Symptom | Fix |
|---|---|
| Probe: 401/403 on all schemes | Regenerate the org API token; check it's an **organisation** key, not an environment key |
| Alert never fires | Prometheus → Status → Targets shows `demo-app` UP? Rules loaded (Status → Rules)? Traffic running? |
| Incident opens but 0 candidates | Toggle the flag, wait ~30s, re-run the incident. The agent builds change history from **feature versions** (all tiers); if you toggled more than 20 min before the alert, the change falls outside the correlation window |
| Console shows "Flagsmith not configured" | `FLAGSMITH_AUTH_TOKEN` empty in the agent's environment |
| Docker build fails on host Python 3.14 | Containers use their own Python 3.12 — this only affects host runs; pip install fresh deps |

## Safety notes

- The agent only ever PATCHes `enabled` on a feature state it can name and justify from the audit trail.
- Auto-reject on approval timeout (fail-safe default), and an alert that self-resolves before a decision cancels the gate.
- `scripts/ship_bad_change.py --off` is the manual override if anything goes sideways.
