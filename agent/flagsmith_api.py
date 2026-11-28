"""Thin client for the Flagsmith Management (Admin) API.

Endpoints used (verified against the official OpenAPI spec):
  GET    /api/v1/projects/
  GET    /api/v1/projects/{id}/environments/
  GET    /api/v1/environments/{env_api_key}/featurestates/
  GET    /api/v1/environments/{env_api_key}/featurestates/{id}/
  PATCH  /api/v1/environments/{env_api_key}/featurestates/{id}/
  GET    /api/v1/projects/{id}/audit/            (paginated)
  GET    /api/v1/projects/{id}/audit/{entry_id}/ (includes change_details)
"""

import json
import logging
from urllib.parse import parse_qs, urlparse

import httpx

log = logging.getLogger("flagwarden.api")


class FlagsmithAPIError(RuntimeError):
    pass


class FlagsmithAdmin:
    def __init__(self, base_url: str, token: str, scheme: str = "Api-Key", timeout: float = 15.0):
        self.base_url = base_url.rstrip("/")
        token = (token or "").strip()
        self._auth_header = f"{scheme} {token}".strip() if token else ""
        self._timeout = timeout

    # ------------------------------------------------------------ internals
    def _request(self, method: str, url: str, params: dict | None = None, json_body: dict | None = None):
        headers = {"Authorization": self._auth_header} if self._auth_header else {}
        try:
            resp = httpx.request(method, url, params=params, json=json_body,
                                 headers=headers, timeout=self._timeout)
        except httpx.HTTPError as exc:
            raise FlagsmithAPIError(f"{method} {url} failed: {exc}") from exc
        if resp.status_code >= 300:
            raise FlagsmithAPIError(
                f"{method} {url} -> HTTP {resp.status_code}: {resp.text[:300]}"
            )
        if not resp.content:
            return None
        return resp.json()

    # ------------------------------------------------------------ metadata
    def list_projects(self) -> list:
        return self._request("GET", f"{self.base_url}/projects/") or []

    def list_environments(self, project_id: int) -> list:
        return self._request("GET", f"{self.base_url}/projects/{project_id}/environments/") or []

    def list_features(self, project_id: int) -> list:
        data = self._request("GET", f"{self.base_url}/projects/{project_id}/features/")
        return data if isinstance(data, list) else data.get("results", [])

    # ------------------------------------------------------------ feature states
    def get_featurestates(self, env_api_key: str) -> list:
        data = self._request("GET", f"{self.base_url}/environments/{env_api_key}/featurestates/")
        return data if isinstance(data, list) else data.get("results", [])

    def get_featurestate(self, env_api_key: str, fs_id: int) -> dict:
        return self._request(
            "GET", f"{self.base_url}/environments/{env_api_key}/featurestates/{fs_id}/"
        )

    def patch_featurestate(self, env_api_key: str, fs_id: int, payload: dict) -> dict:
        return self._request(
            "PATCH",
            f"{self.base_url}/environments/{env_api_key}/featurestates/{fs_id}/",
            json_body=payload,
        )

    # ------------------------------------------------------------ audit trail
    def audit_recent(self, project_id: int, pages: int = 5, page_size: int = 50) -> list:
        """Fetch recent audit entries following pagination up to `pages` pages."""
        out: list = []
        params = {"page": 1, "page_size": page_size}
        for _ in range(pages):
            data = self._request("GET", f"{self.base_url}/projects/{project_id}/audit/",
                                 params=params) or {}
            results = data.get("results", [])
            out.extend(results)
            nxt = data.get("next")
            if not nxt or not results:
                break
            page = parse_qs(urlparse(nxt).query).get("page", [None])[0]
            if not page:
                break
            params = {"page": page, "page_size": page_size}
        return out

    def audit_detail(self, project_id: int, entry_id) -> dict | None:
        try:
            return self._request(
                "GET", f"{self.base_url}/projects/{project_id}/audit/{entry_id}/"
            )
        except FlagsmithAPIError as exc:
            log.warning("audit detail fetch failed for entry %s: %s", entry_id, exc)
            return None

    # ------------------------------------------------------------ v2 feature versioning
    def list_feature_versions(self, env_pk: int, feature_pk: int) -> list:
        data = self._request(
            "GET",
            f"{self.base_url}/environments/{env_pk}/features/{feature_pk}/versions/",
            params={"page_size": 100},
        ) or {}
        return data.get("results", data if isinstance(data, list) else [])

    def get_version_featurestates(self, env_pk: int, feature_pk: int, version_uuid: str) -> list:
        return self._request(
            "GET",
            f"{self.base_url}/environments/{env_pk}/features/{feature_pk}"
            f"/versions/{version_uuid}/featurestates/",
        ) or []

    def get_version_detail(self, env_pk: int, feature_pk: int, version_uuid: str) -> dict:
        """Version detail carries previous_version_uuid (the list response does not)."""
        return self._request(
            "GET",
            f"{self.base_url}/environments/{env_pk}/features/{feature_pk}"
            f"/versions/{version_uuid}/",
        ) or {}

    def create_version(self, env_pk: int, feature_pk: int, feature_states_to_update: list) -> dict:
        return self._request(
            "POST",
            f"{self.base_url}/environments/{env_pk}/features/{feature_pk}/versions/",
            json_body={"feature_states_to_update": feature_states_to_update},
        )

    def publish_version(self, env_pk: int, feature_pk: int, version_uuid: str) -> dict:
        return self._request(
            "POST",
            f"{self.base_url}/environments/{env_pk}/features/{feature_pk}"
            f"/versions/{version_uuid}/publish/",
            json_body={},
        )

    # ------------------------------------------------------------ organisations / users
    def get_organisation_id(self) -> int | None:
        data = self._request("GET", f"{self.base_url}/organisations/") or {}
        results = data.get("results", data if isinstance(data, list) else [])
        return results[0]["id"] if results else None

    def list_org_users(self, org_pk: int) -> dict:
        """Map user id -> display label (email or name) for author attribution."""
        data = self._request("GET", f"{self.base_url}/organisations/{org_pk}/users/")
        results = data.get("results", []) if isinstance(data, dict) else data
        users = {}
        for u in results or []:
            inner = u.get("user") if isinstance(u, dict) else None
            uid = u.get("id")
            label = (inner or u).get("email") or " ".join(
                filter(None, [(inner or u).get("first_name"), (inner or u).get("last_name")]))
            if uid is not None:
                users[uid] = label or f"user {uid}"
        return users

    # ------------------------------------------------------------ high-level mutation
    def set_feature_state(self, env_id: int, env_api_key: str, feature_id: int,
                          fs_id_v1: int, enabled: bool, value: str | None = None) -> tuple[str, dict]:
        """Enable/disable a feature state, transparently handling both APIs.

        Returns ('v1'|'v2', payload). v2 = feature versioning (new Flagsmith
        default): creates a new version with the updated state, then publishes it.
        """
        try:
            payload = {"enabled": enabled}
            if value is not None:
                payload["feature_state_value"] = value
            return "v1", self.patch_featurestate(env_api_key, fs_id_v1, payload)
        except FlagsmithAPIError as exc:
            if "v2 feature versioning" not in str(exc):
                raise

        log.info("v2-versioned environment — using version + publish flow")
        live_uuid = self._live_version_uuid(env_id, feature_id)
        if live_uuid is None:
            raise FlagsmithAPIError("v2 flow: no live feature version found")
        version_fs = self.get_version_featurestates(env_id, feature_id, live_uuid)
        target = next((f for f in version_fs if (f.get("feature")) == feature_id), None)
        if target is None:
            raise FlagsmithAPIError("v2 flow: feature state not found in live version")

        if value is not None:
            typed = {"type": "unicode", "string_value": value}
        else:
            existing = target.get("feature_state_value")
            typed = existing if isinstance(existing, dict) else \
                {"type": "unicode", "string_value": "" if existing is None else str(existing)}

        new_version = self.create_version(env_id, feature_id, [{
            "id": target["id"],
            "enabled": enabled,
            "feature_state_value": typed,
        }])
        self.publish_version(env_id, feature_id, new_version["uuid"])
        return "v2", {"version_uuid": new_version["uuid"], "published": True, "enabled": enabled}

    def _live_version_uuid(self, env_id: int, feature_id: int) -> str | None:
        for v in self.list_feature_versions(env_id, feature_id):
            if v.get("is_live"):
                return v["uuid"]
        return None

    # ------------------------------------------------------------ diagnostics
    def describe_auth(self) -> str:
        scheme, _, tokenish = self._auth_header.partition(" ")
        masked = (tokenish[:4] + "…" + tokenish[-3:]) if len(tokenish) > 10 else ("…" if tokenish else "<empty>")
        return f"{scheme} {masked}".strip()
