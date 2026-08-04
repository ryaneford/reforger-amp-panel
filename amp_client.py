"""Thin wrapper around CubeCoders AMP's REST API.

Every privileged action this app performs -- reading/writing a server's
config, starting/stopping an instance -- goes through this client and
therefore through whatever AMP session it's called with. There is no local
filesystem or SSH access to the AMP host anywhere in this codebase: AMP's own
`Core.GetConfig` / `Core.SetConfig` nodes expose the same values a Generic
Module server stores in its KVP file, and `ADSModule.Start/StopInstance`
covers the lifecycle -- confirmed against a real AMP 2.8 instance (see
Meta.GenericModule.CustomMission / mods / missionHeader).

Because every action runs under the caller's own AMP session, whatever
permissions that AMP user has *is* the permission model -- this client
doesn't implement its own authorization on top.
"""
import requests

DEFAULT_TIMEOUT = 8


class AMPError(Exception):
    pass


class AMPClient:
    def __init__(self, base_url):
        self.base_url = base_url.rstrip("/")

    def _post(self, path, body, timeout=DEFAULT_TIMEOUT):
        try:
            r = requests.post(
                f"{self.base_url}/API{path}",
                json=body,
                headers={"Accept": "application/json"},
                timeout=timeout,
            )
        except requests.RequestException as e:
            raise AMPError(f"could not reach AMP at {self.base_url}: {e}") from e
        try:
            data = r.json()
        except ValueError as e:
            raise AMPError(f"AMP returned non-JSON response ({r.status_code})") from e
        return data

    # ── Panel-level session (ADS) ───────────────────────────────────────

    def login(self, username, password):
        """Log in to the AMP panel itself. Returns a session ID, or None on
        bad credentials. Raises AMPError if AMP itself is unreachable."""
        d = self._post("/Core/Login", {
            "username": username, "password": password,
            "token": "", "rememberMe": False,
        })
        if d.get("success"):
            return d["sessionID"]
        return None

    def get_instances(self, session_id):
        d = self._post("/ADSModule/GetInstances", {"SESSIONID": session_id})
        if isinstance(d, list) and d:
            return d[0].get("AvailableInstances", [])
        return []

    def start_instance(self, session_id, instance_id):
        return self._post("/ADSModule/StartInstance",
                           {"SESSIONID": session_id, "InstanceName": instance_id},
                           timeout=30)

    def stop_instance(self, session_id, instance_id):
        return self._post("/ADSModule/StopInstance",
                           {"SESSIONID": session_id, "InstanceName": instance_id},
                           timeout=30)

    # ── Instance-level session ──────────────────────────────────────────

    def instance_login(self, session_id, instance_id, username, password):
        """Log in to a specific instance's own API surface (required before
        GetConfig/SetConfig/GetUpdates/GetUserList calls on that instance).
        Returns an instance session ID, or None on bad credentials."""
        d = self._post(f"/ADSModule/Servers/{instance_id}/API/Core/Login", {
            "SESSIONID": session_id, "username": username, "password": password,
            "token": "", "rememberMe": False,
        })
        if d.get("success"):
            return d["sessionID"]
        return None

    def get_config(self, instance_id, instance_session, node):
        d = self._post(f"/ADSModule/Servers/{instance_id}/API/Core/GetConfig",
                        {"SESSIONID": instance_session, "node": node})
        if self._unauthorized(d):
            raise AMPError("instance session expired or lacks permission for this node")
        return d.get("CurrentValue")

    def set_config(self, instance_id, instance_session, node, value):
        d = self._post(f"/ADSModule/Servers/{instance_id}/API/Core/SetConfig",
                        {"SESSIONID": instance_session, "node": node, "value": value})
        if self._unauthorized(d):
            raise AMPError("instance session expired or lacks permission for this node")
        if d.get("Status") is False:
            raise AMPError(f"AMP rejected SetConfig for {node}: {d.get('Reason', 'unknown reason')}")
        return d

    def get_updates(self, instance_id, instance_session):
        d = self._post(f"/ADSModule/Servers/{instance_id}/API/Core/GetUpdates",
                        {"SESSIONID": instance_session})
        if self._unauthorized(d):
            raise AMPError("instance session expired or lacks permission")
        return d

    def get_user_list(self, instance_id, instance_session):
        d = self._post(f"/ADSModule/Servers/{instance_id}/API/Core/GetUserList",
                        {"SESSIONID": instance_session})
        if self._unauthorized(d):
            raise AMPError("instance session expired or lacks permission")
        if isinstance(d, dict):
            return list(d.keys())
        return []

    @staticmethod
    def _unauthorized(d):
        return isinstance(d, dict) and "Unauthorized" in str(d.get("Title", ""))
