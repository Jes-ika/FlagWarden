"""FlagWarden demo director: records the screen while running a full incident.

Usage (from repo root):  python devtools/record_demo.py

What it does, in order:
  preflight  — services healthy, agent ARMED, both flags off, traffic flowing
  launch     — opens clean app-windows: console, storefront(?autobuy=1),
               Grafana, and uses your Slack desktop window
  arm        — flips the decoy flag ON (ui_dark_mode_v2), ages it 90s
  record     — captures the primary screen while orchestrating:
               console -> storefront -> grafana -> flip culprit -> storefront
               -> grafana (crater) -> slack (alert card) -> console (gate,
               GLM diagnosis, countdown) -> approve -> console (execution +
               recovery) -> grafana (recovered) -> slack (resolution)
  output     — recordings/<timestamp>.mp4 + recordings/edit_list.txt

Do not touch mouse/keyboard while recording.
"""

import ctypes
import json
import os
import subprocess
import sys
import time
from ctypes import wintypes
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

from _bootstrap import load_env

load_env()

from agent.config import load
from agent.flagsmith_api import FlagsmithAdmin

ROOT = Path(__file__).resolve().parent.parent
OUT_DIR = ROOT / "recordings"
CFG = load()
ADMIN = FlagsmithAdmin(CFG.flagsmith_api_url, CFG.auth_token, CFG.auth_scheme)
ENV_PK, ENV_KEY = 121506, "j85hwtyHHSvWTnB9zRNjRx"
FEATURES = {"culprit": "payment_provider_v2", "decoy": "ui_dark_mode_v2"}

STOREFRONT = "http://localhost:8002/?autobuy=1"
CONSOLE = "http://localhost:8001/"
GRAFANA = "http://localhost:3000/d/flagwarden/"

TITLES = {"console": "Approval Console", "storefront": "Nimbus Store",
          "grafana": "Checkout SLO", "slack": "Slack"}

FPS = 10


# ----------------------------------------------------------------- windows (ctypes)
user32 = ctypes.windll.user32
user32.SetProcessDPIAware()
EWX = ctypes.WINFUNCTYPE(ctypes.c_int, ctypes.wintypes.HWND, ctypes.wintypes.LPARAM)


def _win_size():
    user32.SetProcessDPIAware()
    return (user32.GetSystemMetrics(0) // 2 * 2, user32.GetSystemMetrics(1) // 2 * 2)


def find_hwnd(substr: str):
    found = []
    def cb(hwnd, _):
        if user32.IsWindowVisible(hwnd):
            buf = ctypes.create_unicode_buffer(256)
            user32.GetWindowTextW(hwnd, buf, 256)
            if substr.lower() in (buf.value or "").lower():
                found.append(hwnd)
        return 1
    user32.EnumWindows(EWX(cb), 0)
    return found[0] if found else None


def focus_window(substr: str) -> bool:
    hwnd = find_hwnd(substr)
    if not hwnd:
        print(f"    (window '{substr}' not found — skipping shot)")
        return False
    W, H = _win_size()
    user32.ShowWindow(hwnd, 9)            # SW_RESTORE
    user32.MoveWindow(hwnd, 0, 0, W, H - 40, True)
    user32.SetForegroundWindow(hwnd) if user32.SetForegroundWindow(hwnd) else None
    time.sleep(0.6)
    return True


def launch_app_windows():
    for url in (CONSOLE, STOREFRONT, GRAFANA):
        os.system(f'start msedge --app="{url}"')
        time.sleep(3)
    time.sleep(3)


# ----------------------------------------------------------------- helpers
def api(path, method="GET", body=None, base="http://localhost:8001"):
    r = httpx.request(method, f"{base}{path}", json=body, timeout=10)
    return r.json() if r.content else None


def set_flag(name: str, on: bool):
    fs_list = ADMIN.get_featurestates(ENV_KEY)
    features = {f["id"]: f.get("name", "") for f in ADMIN.list_features(56796)}
    fid = next((fid for fid, n in features.items() if n == name), None)
    fs = next((f for f in fs_list if (f["feature"] if isinstance(f["feature"], int)
                                      else f["feature"]["id"]) == fid), None)
    mode, result = ADMIN.set_feature_state(ENV_PK, ENV_KEY, fid, fs["id"], on)
    print(f"  {name} -> enabled={on} ({mode}, v{str(result.get('version_uuid'))[:8]}…)")


def success_rate():
    q = ('100*sum(rate(checkout_requests_total{result="success"}[30s]))'
         "/clamp_min(sum(rate(checkout_requests_total[30s])), 0.0001)")
    try:
        d = httpx.get("http://localhost:9090/api/v1/query", params={"query": q}, timeout=5).json()
        res = d["data"]["result"]
        return float(res[0]["value"][1]) if res else None
    except Exception:
        return None


def preflight():
    print("== preflight ==")
    if api("/api/healthz") is None:
        raise SystemExit("agent not reachable — docker compose up -d")
    st = api("/api/state")
    if st["incident"] and st["incident"]["state"] not in ("RESOLVED", "REJECTED", "EXPIRED", "FAILED"):
        raise SystemExit("incident active — docker compose restart agent first")
    fs = ADMIN.get_featurestates(ENV_KEY)
    names = {f["feature"] if isinstance(f["feature"], int) else f["feature"]["id"]: f["enabled"] for f in fs}
    features = {f["id"]: f.get("name", "") for f in ADMIN.list_features(56796)}
    for fid, enabled in names.items():
        if features.get(fid) in FEATURES.values() and enabled:
            set_flag(features[fid], False)
    rate = success_rate()
    print(f"  success rate now: {rate and round(rate, 1)}%")
    if rate is None or rate < 80:
        raise SystemExit("traffic not flowing — start devtools/traffic_gen.py first")
    print("  preflight OK")


# ----------------------------------------------------------------- capture
class Recorder:
    """Screen capture via ffmpeg gdigrab — output is guaranteed real-time."""

    def __init__(self, path: Path):
        import imageio_ffmpeg
        ff = imageio_ffmpeg.get_ffmpeg_exe()
        user32.SetProcessDPIAware()
        w, h = user32.GetSystemMetrics(0) // 2 * 2, user32.GetSystemMetrics(1) // 2 * 2
        self.proc = subprocess.Popen(
            [ff, "-y", "-f", "gdigrab", "-framerate", str(FPS),
             "-offset_x", "0", "-offset_y", "0", "-video_size", f"{w}x{h}",
             "-i", "desktop", "-c:v", "libx264", "-preset", "veryfast",
             "-pix_fmt", "yuv420p", str(path)],
            stdin=subprocess.PIPE, stderr=subprocess.DEVNULL)
        self.edl = []
        self.t0 = None

    def start(self):
        self.t0 = time.time()
        time.sleep(1)                            # let ffmpeg spin up

    def mark(self, label: str):
        t = time.time() - self.t0
        self.edl.append(f"{int(t // 60):02d}:{int(t % 60):02d}  {label}")
        print(f"  [{int(t // 60):02d}:{int(t % 60):02d}] {label}")

    def stop(self):
        try:
            self.proc.communicate(input=b"q", timeout=15)
        except Exception:  # noqa: BLE001
            self.proc.kill()


# ----------------------------------------------------------------- orchestration
def main():
    preflight()
    OUT_DIR.mkdir(exist_ok=True)
    stamp = time.strftime("%Y%m%d_%H%M%S")
    video_path = OUT_DIR / f"flagwarden_demo_{stamp}.mp4"

    print("== opening app windows ==")
    launch_app_windows()

    print("== arming: decoy ON, aging 90s ==")
    set_flag(FEATURES["decoy"], True)
    time.sleep(90)

    print(f"== RECORDING -> {video_path.name} ==")
    rec = Recorder(video_path)
    rec.start()
    time.sleep(2)
    rec.mark("console: armed, all clear")

    focus_window(TITLES["console"]);       time.sleep(10)
    rec.mark("storefront: healthy orders (autobuy)")
    focus_window(TITLES["storefront"]);    time.sleep(9)
    rec.mark("grafana: healthy baseline")
    focus_window(TITLES["grafana"]);       time.sleep(8)

    print("  culprit flip!")
    rec.mark("culprit flag flipped ON (off-camera)")
    set_flag(FEATURES["culprit"], True)

    rec.mark("storefront: badge flips, orders start failing")
    focus_window(TITLES["storefront"]);    time.sleep(10)
    rec.mark("grafana: the crater")
    focus_window(TITLES["grafana"])

    # hold grafana until the gate opens (alert ~30-45s + analysis ~15-30s)
    deadline = time.time() + 100
    opened = False
    while time.time() < deadline:
        inc = (api("/api/state") or {}).get("incident")
        if inc and inc["state"] == "AWAITING_APPROVAL":
            opened = True
            break
        time.sleep(2)
    if not opened:
        rec.mark("gate did not open — saving partial take")
        rec.stop()
        raise SystemExit("gate never opened — check agent logs, then re-run")

    rec.mark("slack: incident card lands")
    focus_window(TITLES["slack"]);         time.sleep(8)
    rec.mark("console: GLM diagnosis + countdown (hold on this!)")
    focus_window(TITLES["console"]);       time.sleep(24)
    rec.mark("human approves")
    api("/api/decision", "POST", {"decision": "approve"})

    # hold console through execution + recovery
    deadline = time.time() + 150
    while time.time() < deadline:
        inc = (api("/api/state") or {}).get("incident")
        if inc and inc["state"] == "RESOLVED":
            break
        time.sleep(2)
    time.sleep(6)
    rec.mark("RESOLVED banner + MTTR")

    rec.mark("grafana: recovered")
    focus_window(TITLES["grafana"]);       time.sleep(10)
    rec.mark("slack: resolution message")
    focus_window(TITLES["slack"]);         time.sleep(8)

    rec.stop()
    (OUT_DIR / "edit_list.txt").write_text("\n".join(rec.edl), encoding="utf-8")
    print()
    print(f"DONE: {video_path}")
    print(f"edit list:\n" + "\n".join(rec.edl))


if __name__ == "__main__":
    main()
