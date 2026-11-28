"""Mock Flagsmith Management API for offline development and smoke tests.

Mirrors the response shapes FlagWarden reads (v2 feature versioning flavour):
  GET   /api/v1/projects/
  GET   /api/v1/projects/1/environments/
  GET   /api/v1/projects/1/features/
  GET   /api/v1/environments/{key}/featurestates/          (env-level, SDK view)
  PATCH /api/v1/environments/{key}/featurestates/{id}/     (classic write path)
  GET   /api/v1/environments/{pk}/features/{fpk}/versions/             (v2 history)
  GET   /api/v1/environments/{pk}/features/{fpk}/versions/{uuid}/featurestates/
  GET   /api/v1/organisations/ · /organisations/1/users/ · /organisations/1/audit/
  POST  /dev/toggle   {enabled: true|false} — test hook (creates a new version)

Run:  uvicorn mock_flagsmith:app --port 9000   (from devtools/)
"""

import uuid
from datetime import datetime, timezone

from fastapi import FastAPI

app = FastAPI(title="mock-flagsmith")

FEATURE_ID = 55
FEATURE_NAME = "payment_provider_v2"
ORG_PK = 1
ENV_PK = {"mock-prod-key": 101, "mock-dev-key": 102}
ENV_NAME = {101: "Production", 102: "Development"}

STATE = {
    "environments": [
        {"id": 101, "name": "Production", "api_key": "mock-prod-key"},
        {"id": 102, "name": "Development", "api_key": "mock-dev-key"},
    ],
    "featurestates": {
        "mock-prod-key": {"id": 551, "feature": {"id": FEATURE_ID, "name": FEATURE_NAME},
                          "enabled": False, "feature_state_value": "pay-v2",
                          "multivariate_feature_state_values": []},
        "mock-dev-key": {"id": 552, "feature": {"id": FEATURE_ID, "name": FEATURE_NAME},
                         "enabled": False, "feature_state_value": "pay-v2",
                         "multivariate_feature_state_values": []},
    },
    "versions": {},   # env_pk -> [version dicts, oldest first]
}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _initial_version(env_pk: int) -> dict:
    return {
        "uuid": str(uuid.uuid4()), "is_live": True, "published": True,
        "live_from": _now(), "created_at": _now(),
        "published_by": None, "created_by": None, "previous_version_uuid": None,
        "description": "initial version",
    }


for pk in ENV_PK.values():
    STATE["versions"][pk] = [_initial_version(pk)]


def _append_version(env_pk: int) -> dict:
    versions = STATE["versions"][env_pk]
    previous = next((v for v in reversed(versions) if v["is_live"]), None)
    for v in versions:
        v["is_live"] = False
    new = {
        "uuid": str(uuid.uuid4()), "is_live": True, "published": True,
        "live_from": _now(), "created_at": _now(),
        "published_by": None, "created_by": None,
        "previous_version_uuid": previous["uuid"] if previous else None,
        "description": "flag toggled",
    }
    versions.append(new)
    return new


@app.get("/api/v1/projects/")
def projects():
    return [{"id": 1, "name": "Nimbus Store"}]


@app.get("/api/v1/projects/{pid}/environments/")
def environments(pid: int):
    return STATE["environments"]


@app.get("/api/v1/projects/{pid}/features/")
def features(pid: int):
    return [{"id": FEATURE_ID, "name": FEATURE_NAME, "type": "FEATURE"}]


@app.get("/api/v1/environments/{key}/featurestates/")
def featurestates(key: str):
    return [STATE["featurestates"][key]]


@app.patch("/api/v1/environments/{key}/featurestates/{fsid}/")
async def patch_featurestate(key: str, fsid: int, body: dict):
    fs = STATE["featurestates"][key]
    old = fs["enabled"]
    if "enabled" in body:
        fs["enabled"] = bool(body["enabled"])
    if "feature_state_value" in body:
        fs["feature_state_value"] = body["feature_state_value"]
    if old != fs["enabled"]:
        _append_version(ENV_PK[key])
    return fs


@app.get("/api/v1/environments/{env_pk}/features/{feature_pk}/versions/")
def feature_versions(env_pk: int, feature_pk: int):
    return {"count": len(STATE["versions"][env_pk]), "next": None, "previous": None,
            "results": list(reversed(STATE["versions"][env_pk]))}


@app.get("/api/v1/environments/{env_pk}/features/{feature_pk}/versions/{version_uuid}/featurestates/")
def version_featurestates(env_pk: int, feature_pk: int, version_uuid: str):
    fs = dict(STATE["featurestates"][next(k for k, v in ENV_PK.items() if v == env_pk)])
    fs["feature"] = FEATURE_ID  # versioned serializer returns the bare int id
    return [fs]


@app.get("/api/v1/organisations/")
def organisations():
    return {"count": 1, "next": None, "previous": None,
            "results": [{"id": ORG_PK, "name": "Acme Inc."}]}


@app.get("/api/v1/organisations/{org_pk}/users/")
def org_users(org_pk: int):
    return [{"id": 1, "email": "dev@acme.io", "first_name": "Sam", "last_name": "Runk"}]


@app.get("/api/v1/organisations/{org_pk}/audit/")
def org_audit(org_pk: int, page_size: int = 100):
    # Audit log API is Enterprise-gated on Flagsmith Cloud — mock the same.
    return {"count": 0, "next": None, "previous": None, "results": []}


@app.post("/dev/toggle")
async def dev_toggle(body: dict):
    """Test hook: flip the production flag; writes a version event (v2-style)."""
    fs = STATE["featurestates"]["mock-prod-key"]
    fs["enabled"] = bool(body.get("enabled", True))
    _append_version(ENV_PK["mock-prod-key"])
    return {"enabled": fs["enabled"], "versions": len(STATE["versions"][101])}
