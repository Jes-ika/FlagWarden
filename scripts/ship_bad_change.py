"""Simulate 'a teammate shipped a bad change': toggle a flag via the Flagsmith
Management API — exactly what a deploy script would do.

  python scripts/ship_bad_change.py --on    [--flag payment_provider_v2] [--env production]
  python scripts/ship_bad_change.py --off
"""

import argparse

from _bootstrap import load_env  # imports repo root onto sys.path first

from agent.config import load
from agent.flagsmith_api import FlagsmithAdmin

load_env()
cfg = load()


def main() -> None:
    ap = argparse.ArgumentParser()
    group = ap.add_mutually_exclusive_group(required=True)
    group.add_argument("--on", action="store_true", help="enable the flag (cause the incident)")
    group.add_argument("--off", action="store_true", help="disable the flag (manual mitigation)")
    ap.add_argument("--flag", default="payment_provider_v2")
    ap.add_argument("--env", default="production")
    args = ap.parse_args()

    if not cfg.auth_token:
        raise SystemExit("Set FLAGSMITH_AUTH_TOKEN in .env first (see SETUP.md).")

    admin = FlagsmithAdmin(cfg.flagsmith_api_url, cfg.auth_token, cfg.auth_scheme)
    projects = admin.list_projects()
    project = next((p for p in projects if p["id"] == cfg.project_id), projects[0])
    envs = admin.list_environments(project["id"])
    env = next((e for e in envs if args.env.lower() in (e.get("name") or "").lower()), None)
    if env is None:
        raise SystemExit(f"Environment matching '{args.env}' not found in {[(e.get('name')) for e in envs]}")

    features_by_id = {f["id"]: f.get("name", "") for f in admin.list_features(project["id"])}

    fs = admin.get_featurestates(env["api_key"])
    target = next((f for f in fs
                   if ((f.get("feature") or {}).get("name")
                       if isinstance(f.get("feature"), dict)
                       else features_by_id.get(f.get("feature"))) == args.flag), None)
    if target is None:
        raise SystemExit(f"Flag '{args.flag}' not found. Available: "
                         f"{sorted(set(features_by_id.values()))}")

    feature_id = next((fid for fid, name in features_by_id.items() if name == args.flag), None)

    mode, result = admin.set_feature_state(env["id"], env["api_key"], feature_id,
                                           target["id"], args.on)
    label = f"published version {str(result.get('version_uuid'))[:8]}…" if mode == "v2" \
        else f"feature_state #{target['id']}"
    print(f"'{args.flag}' in {env.get('name')}: enabled={args.on} ({mode} path, {label}) "
          f"— change recorded in Flagsmith version history.")


if __name__ == "__main__":
    main()
