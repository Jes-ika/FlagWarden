"""Day-1 de-risk tool: verify Flagsmith Management API access end to end.

  python scripts/probe_flagsmith.py

Checks auth (trying several header schemes if needed), lists the project,
environments, feature states, and pulls recent audit entries. Run this BEFORE
anything else after creating your Flagsmith keys.
"""

import json

from _bootstrap import load_env  # imports repo root onto sys.path first

from agent.config import load
from agent.flagsmith_api import FlagsmithAdmin, FlagsmithAPIError

load_env()
cfg = load()


def try_schemes() -> FlagsmithAdmin:
    schemes = [cfg.auth_scheme] + [s for s in ("Api-Key", "Api-Token", "Token", "Bearer", "") if s != cfg.auth_scheme]
    last_err: Exception | None = None
    for scheme in schemes:
        admin = FlagsmithAdmin(cfg.flagsmith_api_url, cfg.auth_token, scheme)
        try:
            projects = admin.list_projects()
            print(f"[auth] OK with scheme '{scheme}' — {len(projects)} project(s) visible")
            return admin
        except FlagsmithAPIError as exc:
            print(f"[auth] scheme '{scheme or '<none>'}' failed: {exc}")
            last_err = exc
    raise SystemExit(f"\nAll auth schemes failed. Check FLAGSMITH_AUTH_TOKEN. Last error: {last_err}")


def main() -> None:
    if not cfg.auth_token:
        raise SystemExit("Set FLAGSMITH_AUTH_TOKEN in .env first (see SETUP.md).")

    admin = try_schemes()
    projects = admin.list_projects()
    print("\n== projects ==")
    for p in projects:
        print(f"  #{p['id']}  {p.get('name')}")

    project = next((p for p in projects if p["id"] == cfg.project_id), projects[0])
    print(f"\n== environments of project #{project['id']} '{project.get('name')}' ==")
    envs = admin.list_environments(project["id"])
    for env in envs:
        print(f"  #{env['id']}  {env.get('name'):20s} api_key={env.get('api_key')}")

    features_by_id = {}
    for f in admin.list_features(project["id"]):
        features_by_id[f["id"]] = f.get("name", f"feature {f['id']}")
    print(f"\n== features of project ({len(features_by_id)}) ==")
    for fid, name in features_by_id.items():
        print(f"  #{fid}  {name}")

    total_fs = 0
    for env in envs:
        fs = admin.get_featurestates(env["api_key"])
        total_fs += len(fs)
        print(f"\n== feature states in '{env.get('name')}' ({len(fs)}) ==")
        for item in fs:
            feature = item.get("feature")
            fid = feature.get("id") if isinstance(feature, dict) else feature
            name = (feature.get("name") if isinstance(feature, dict) else None) \
                or features_by_id.get(fid, "?")
            print(f"  fs#{item['id']:>4}  {name:28s} enabled={str(item.get('enabled')):5s} "
                  f"value={item.get('feature_state_value')!r}")

    entries = admin.audit_recent(project["id"], pages=2)
    print(f"\n== recent audit entries ({len(entries)} fetched) ==")
    for e in entries[:12]:
        author = (e.get("author") or {}).get("email", "?")
        print(f"  [{e.get('created_date')}] {e.get('log')!r} by {author} "
              f"(type={e.get('related_object_type')}, system={e.get('is_system_event')})")

    detail_id = next((e["id"] for e in entries if e.get("related_object_type") == "FEATURE_STATE"), None)
    if detail_id:
        det = admin.audit_detail(project["id"], detail_id)
        print(f"\n== sample change_details for audit #{detail_id} ==")
        print(json.dumps({"change_type": det.get("change_type"),
                          "change_details": det.get("change_details")}, indent=1))

    print(f"\nPROBE COMPLETE — {total_fs} feature states, {len(entries)} audit entries. You're good to go.")


if __name__ == "__main__":
    main()
