"""Loads a deployment's servers.yaml + its map catalog + rotation profiles.

Nothing about a specific community (AMP URL, which instances, map list,
faction names) lives in code -- it's all data, loaded here once at startup.
"""
import json
import os

import yaml

DATA_DIR = os.environ.get("DATA_DIR", "data")
SERVERS_CONFIG_PATH = os.environ.get("SERVERS_CONFIG", os.path.join(DATA_DIR, "servers.yaml"))
PROFILES_DIR = os.environ.get("PROFILES_DIR", "profiles")


class ConfigError(Exception):
    pass


class Config:
    def __init__(self, path=SERVERS_CONFIG_PATH):
        if not os.path.exists(path):
            raise ConfigError(
                f"{path} not found. Copy data/servers.example.yaml to {path} "
                f"and fill in your own AMP URL / servers / map catalog."
            )
        with open(path, encoding="utf-8") as f:
            raw = yaml.safe_load(f) or {}

        self.site_name = raw.get("site_name", "Reforger AMP Panel")
        self.amp_url = raw["amp_url"]
        bot = raw.get("status_bot") or {}
        self.status_bot_username = bot.get("username") or None
        self.status_bot_password = bot.get("password") or None

        self.servers = raw.get("servers", [])
        self._servers_by_key = {s["server_key"]: s for s in self.servers}
        self._servers_by_instance = {s["instance_id"]: s for s in self.servers}

        catalog_path = raw.get("map_catalog_path", os.path.join(DATA_DIR, "map_catalog.json"))
        self.map_catalog_path = catalog_path

        self._profiles = {}

    def server_by_key(self, key):
        return self._servers_by_key.get(key)

    def server_by_instance(self, instance_id):
        return self._servers_by_instance.get(instance_id)

    def server_keys(self):
        return list(self._servers_by_key.keys())

    def load_map_catalog(self):
        try:
            with open(self.map_catalog_path, encoding="utf-8") as f:
                return json.load(f).get("maps", [])
        except (FileNotFoundError, json.JSONDecodeError):
            return []

    def write_map_catalog(self, maps):
        with open(self.map_catalog_path, encoding="utf-8") as f:
            data = json.load(f)
        data["maps"] = maps
        tmp = self.map_catalog_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
        os.replace(tmp, self.map_catalog_path)

    def rotation_profile(self, name):
        """Loads and caches profiles/<name>.yaml -- the node/fields/
        compatibility table a "Rotate Factions"-style action uses. Returns
        None if the server has no rotation_profile configured or the file
        doesn't exist (rotation is an optional feature per server)."""
        if not name:
            return None
        if name not in self._profiles:
            path = os.path.join(PROFILES_DIR, f"{name}.yaml")
            if not os.path.exists(path):
                self._profiles[name] = None
            else:
                with open(path, encoding="utf-8") as f:
                    self._profiles[name] = yaml.safe_load(f)
        return self._profiles[name]
