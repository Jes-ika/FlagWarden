"""Change-history discovery for the correlator.

Primary source: the **feature versions** endpoint (available on all Flagsmith
tiers, including Flagsmith Cloud free tier) — every version carries created_at /
live_from / published_by / created_by / previous_version_uuid.

Secondary source: the audit-log API (Enterprise-gated on Flagsmith Cloud; empty
here) — merged in when present so self-hosted / enterprise users get richer
author + change_details data.
"""

import logging

from .correlator import parse_dt

log = logging.getLogger("flagwarden.changes")


def build_change_events(admin, envs: list, features: list, users_by_id: dict | None = None) -> list:
    """Return unified, newest-first change events across envs × features.

    Each event:
      {ts, env_id, env_api_key, env_name, feature_id, feature_name,
       author, version_uuid, previous_version_uuid, source, audit_id?}
    """
    users_by_id = users_by_id or {}
    events: list = []

    for env in envs:
        for feat in features:
            try:
                versions = admin.list_feature_versions(env["id"], feat["id"])
            except Exception as exc:  # noqa: BLE001
                log.warning("versions fetch failed for env=%s feature=%s: %s",
                            env.get("name"), feat.get("name"), exc)
                continue

            # The list response omits previous_version_uuid (and the detail
            # route isn't exposed) — link versions by created_at ordering.
            ordered = sorted(versions, key=lambda x: parse_dt(x.get("created_at")))
            prev_map: dict = {}
            index_map: dict = {}
            prev = None
            for i, v in enumerate(ordered, start=1):
                prev_map[v["uuid"]] = prev
                index_map[v["uuid"]] = i
                prev = v["uuid"]

            description = (feat.get("description") or "").strip()
            for v in versions:
                author_id = v.get("published_by") or v.get("created_by")
                author = users_by_id.get(author_id) or (
                    f"user {author_id}" if author_id else "via API key / automation")
                events.append({
                    "ts": v.get("live_from") or v.get("created_at"),
                    "env_id": env["id"],
                    "env_api_key": env["api_key"],
                    "env_name": env.get("name") or f"env {env['id']}",
                    "feature_id": feat["id"],
                    "feature_name": feat.get("name") or f"feature {feat['id']}",
                    "feature_description": description,
                    "author": author,
                    "version_uuid": v.get("uuid"),
                    "version_index": index_map.get(v["uuid"]),
                    "previous_version_uuid": prev_map.get(v["uuid"]),
                    "source": "versions",
                })

    # audit-log merge (when the tier has it) — richer author + change_details
    try:
        org_pk = admin.get_organisation_id()
        if org_pk:
            audit = admin._request(
                "GET", f"{admin.base_url}/organisations/{org_pk}/audit/",
                params={"page_size": 100},
            )
            for e in (audit.get("results", []) if isinstance(audit, dict) else audit):
                events.append({
                    "ts": e.get("created_date"),
                    "env_id": (e.get("environment") or {}).get("id"),
                    "env_api_key": (e.get("environment") or {}).get("api_key"),
                    "env_name": (e.get("environment") or {}).get("name") or "unknown env",
                    "feature_id": None,
                    "feature_name": e.get("log") or "",
                    "author": (e.get("author") or {}).get("email") or "unknown",
                    "version_uuid": None,
                    "previous_version_uuid": None,
                    "source": "audit",
                    "audit_id": e.get("id"),
                })
    except Exception as exc:  # noqa: BLE001
        log.info("audit-log merge skipped (%s) — using version history only", exc)

    events.sort(key=lambda ev: parse_dt(ev.get("ts")), reverse=True)
    return events


def version_diff(admin, env_pk: int, feature_pk: int, event: dict) -> list:
    """Diff a version's feature state against its predecessor (enabled/value)."""
    current = _fs_for_feature(admin, env_pk, feature_pk, event.get("version_uuid"))
    previous = _fs_for_feature(admin, env_pk, feature_pk, event.get("previous_version_uuid"))

    diff = []
    if previous is None:
        diff.append({"field": "version", "old": "—", "new": "initial version"})
        return diff
    if current is None:
        return diff

    if bool(previous.get("enabled")) != bool(current.get("enabled")):
        diff.append({"field": "enabled", "old": bool(previous.get("enabled")),
                     "new": bool(current.get("enabled"))})

    prev_val = _plain_value(previous.get("feature_state_value"))
    cur_val = _plain_value(current.get("feature_state_value"))
    if prev_val != cur_val:
        diff.append({"field": "value", "old": prev_val, "new": cur_val})
    return diff


def _fs_for_feature(admin, env_pk: int, feature_pk: int, version_uuid: str | None):
    if not version_uuid:
        return None
    try:
        for fs in admin.get_version_featurestates(env_pk, feature_pk, version_uuid):
            if fs.get("feature") == feature_pk or isinstance(fs.get("feature"), dict):
                return fs
        return None
    except Exception as exc:  # noqa: BLE001
        log.warning("version fs fetch failed (version=%s): %s", version_uuid, exc)
        return None


def _plain_value(v) -> str:
    if isinstance(v, dict):
        return v.get("string_value", v)
    return v
