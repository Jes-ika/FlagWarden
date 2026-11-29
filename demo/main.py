"""FlagWarden demo storefront.

A small e-commerce app whose checkout path is gated by a Flagsmith feature flag
(`payment_provider_v2`). When the flag is enabled in the production environment,
checkout requests start failing (simulated gateway bug in provider v2) — this is
the "incident" that FlagWarden detects, diagnoses and (with human approval) kills.

No build step, no external assets: everything is served from this single module.
"""

import asyncio
import logging
import os
import random
import time
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse, JSONResponse, Response
from prometheus_client import CONTENT_TYPE_LATEST, Counter, Histogram, generate_latest
from pydantic import BaseModel

FLAG_NAME = os.getenv("DEMO_FLAG_NAME", "payment_provider_v2")
ENV_KEY = os.getenv("FLAGSMITH_ENV_KEY", "").strip()

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
log = logging.getLogger("demo-app")

# ---------------------------------------------------------------- metrics
CHECKOUT_TOTAL = Counter(
    "checkout_requests_total", "Checkout attempts", ["result", "provider"]
)
CHECKOUT_LATENCY = Histogram(
    "checkout_latency_seconds", "Checkout handling latency", ["provider"],
    buckets=(0.05, 0.1, 0.2, 0.5, 1.0, 1.5, 2.0, 3.0),
)

# ---------------------------------------------------------------- flagsmith
_flagsmith = None
flags_mode = "mock-off"  # "local-eval" | "mock-off"

if ENV_KEY:
    try:
        from flagsmith import Flagsmith

        _flagsmith = Flagsmith(
            environment_key=ENV_KEY,
            enable_local_evaluation=True,
            environment_refresh_interval_seconds=5,
            default_flag_handler=lambda name, fallback: fallback,
        )
        flags_mode = "local-eval"
        log.info("Flagsmith local evaluation enabled (refresh=5s)")
    except Exception as exc:  # noqa: BLE001
        log.error("Flagsmith SDK init failed (%s) — flag defaults to OFF", exc)
else:
    log.warning("FLAGSMITH_ENV_KEY not set — payment_provider_v2 always OFF (mock mode)")


def provider_version() -> str:
    """Evaluate the flag; fail safe to v1 on any error."""
    if _flagsmith is None:
        return "v1"
    try:
        enabled = _flagsmith.get_environment_flags().is_feature_enabled(FLAG_NAME)
        return "v2" if enabled else "v1"
    except Exception as exc:  # noqa: BLE001
        log.error("Flag evaluation failed (%s) — failing safe to v1", exc)
        return "v1"


# ---------------------------------------------------------------- app
@asynccontextmanager
async def _lifespan(app: FastAPI):
    log.info("Demo storefront up — flag=%s mode=%s", FLAG_NAME, flags_mode)
    yield


app = FastAPI(title="flagwarden-demo", lifespan=_lifespan)


class CheckoutRequest(BaseModel):
    sku: str = "nimbus-pro"
    quantity: int = 1


@app.get("/", response_class=HTMLResponse)
async def index():
    return STOREFRONT_HTML


@app.get("/api/config")
async def config():
    version = provider_version()
    return {
        "provider": version,
        "flag": FLAG_NAME,
        "label": f"PayV2 (experimental rollout)" if version == "v2" else "PayV1 (stable)",
        "flags_mode": flags_mode,
    }


@app.post("/api/checkout")
async def checkout(body: CheckoutRequest):
    provider = provider_version()
    started = time.monotonic()
    if provider == "v2":
        # Simulated bug in the freshly rolled-out provider: hangs then times out.
        await asyncio.sleep(1.2)
        CHECKOUT_TOTAL.labels(result="failure", provider=provider).inc()
        CHECKOUT_LATENCY.labels(provider=provider).observe(time.monotonic() - started)
        raise HTTPException(status_code=504, detail="PAYV2-9002: payment gateway timeout")

    await asyncio.sleep(random.uniform(0.05, 0.2))
    # Tiny baseline failure rate keeps the graphs realistic (and the alert quiet).
    failed = random.random() < 0.02
    CHECKOUT_TOTAL.labels(result="failure" if failed else "success", provider=provider).inc()
    CHECKOUT_LATENCY.labels(provider=provider).observe(time.monotonic() - started)
    if failed:
        raise HTTPException(status_code=502, detail="PAYV1-0502: transient gateway error")
    return {
        "status": "ok",
        "order_id": f"ORD-{random.randint(100000, 999999)}",
        "provider": provider,
    }


@app.get("/metrics")
async def metrics():
    return Response(content=generate_latest(), media_type=CONTENT_TYPE_LATEST)


@app.get("/healthz")
async def healthz():
    return {"status": "ok", "flag": FLAG_NAME, "provider": provider_version(), "flags_mode": flags_mode}


STOREFRONT_HTML = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8"/>
<meta name="viewport" content="width=device-width, initial-scale=1"/>
<title>Nimbus Store</title>
<style>
  :root { --bg:#0b0f14; --panel:#121821; --border:#1e2630; --text:#d7dee8; --dim:#7b8794;
          --green:#3ddc97; --red:#ff5470; --amber:#ffb454; }
  * { box-sizing:border-box; margin:0; }
  body { background:var(--bg); color:var(--text); font-family:ui-sans-serif,system-ui,Segoe UI,sans-serif;
         min-height:100vh; display:flex; flex-direction:column; }
  header { padding:22px 32px; border-bottom:1px solid var(--border); display:flex;
           justify-content:space-between; align-items:center; }
  header h1 { font-size:20px; letter-spacing:.4px; }
  header span { color:var(--dim); font-size:13px; }
  main { flex:1; display:grid; grid-template-columns:repeat(3,1fr); gap:20px; padding:32px; max-width:980px; margin:0 auto; width:100%; }
  .card { background:var(--panel); border:1px solid var(--border); border-radius:12px; padding:20px;
          display:flex; flex-direction:column; gap:10px; }
  .emoji { font-size:40px; }
  .card h3 { font-size:16px; }
  .price { font-size:22px; font-weight:700; color:var(--green); }
  .card button { margin-top:auto; background:#182433; color:var(--text); border:1px solid #2a3a4f;
                 border-radius:8px; padding:10px; font-size:14px; cursor:pointer; transition:.15s; }
  .card button:hover { background:#223349; border-color:#3b506e; }
  #badge { position:fixed; left:16px; bottom:16px; padding:8px 14px; border-radius:999px;
           font-size:12px; font-family:ui-monospace,monospace; background:var(--panel);
           border:1px solid var(--border); color:var(--dim); }
  #badge.v2 { color:var(--amber); border-color:#5a4023; }
  #toast { position:fixed; right:16px; bottom:16px; display:flex; flex-direction:column; gap:8px; }
  .toast { padding:10px 16px; border-radius:10px; font-size:13px; animation:pop .18s ease-out;
           border:1px solid var(--border); background:var(--panel); }
  .ok { border-color:#1d4d38; color:var(--green); }
  .err { border-color:#5a2331; color:var(--red); }
  @keyframes pop { from { transform:translateY(8px); opacity:0; } }
</style>
</head>
<body>
<header><h1>◆ Nimbus Store</h1><span>demo storefront — FlagWarden incident target</span></header>
<main>
  <div class="card"><div class="emoji">🛴</div><h3>Nimbus Scooter</h3><div class="price">$499</div>
    <button onclick="buy('nimbus-scooter')">Buy now</button></div>
  <div class="card"><div class="emoji">🎧</div><h3>Nimbus Buds Pro</h3><div class="price">$129</div>
    <button onclick="buy('nimbus-buds')">Buy now</button></div>
  <div class="card"><div class="emoji">⌚</div><h3>Nimbus Watch</h3><div class="price">$249</div>
    <button onclick="buy('nimbus-watch')">Buy now</button></div>
</main>
<div id="badge">payments: …</div>
<div id="toast"></div>
<script>
function toast(msg, cls) {
  const t = document.createElement('div');
  t.className = 'toast ' + cls; t.textContent = msg;
  document.getElementById('toast').appendChild(t);
  setTimeout(() => t.remove(), 4200);
}
async function buy(sku) {
  try {
    const r = await fetch('/api/checkout', {method:'POST', headers:{'Content-Type':'application/json'},
                                            body: JSON.stringify({sku, quantity:1})});
    const j = await r.json();
    if (r.ok) toast('✅ Order ' + j.order_id + ' confirmed via ' + j.provider.toUpperCase(), 'ok');
    else toast('❌ ' + (j.detail || 'payment failed'), 'err');
  } catch { toast('❌ network error', 'err'); }
}
async function pollConfig() {
  try {
    const j = await (await fetch('/api/config')).json();
    const b = document.getElementById('badge');
    b.textContent = 'payments: ' + j.label + ' · flag=' + j.flag + '=' + (j.provider==='v2'?'ON':'off');
    b.classList.toggle('v2', j.provider === 'v2');
  } catch {}
}
pollConfig(); setInterval(pollConfig, 3000);
// dev: ?autobuy=1 simulates a customer buying every 3s (for screen-recorded demos)
if (location.search.indexOf('autobuy') !== -1) setTimeout(() => buy('nimbus-scooter'), 1500) || setInterval(() => buy('nimbus-buds'), 3000);
</script>
</body>
</html>"""
