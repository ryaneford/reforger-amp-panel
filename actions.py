"""Business logic for privileged AMP actions: push a map, rotate factions.

Both go: stop instance -> write config via AMP's API -> start instance.
No local files, no root, no SSH -- see amp_client.py.
"""
import random
import re
import time

from amp_client import AMPError

MOD_ENTRY_RE = re.compile(
    r'\{\s*"modId"\s*:\s*"([0-9A-Fa-f]+)"\s*,\s*"name"\s*:\s*"([^"]*)"\s*\}'
)


def parse_mods(mods_value):
    """Ordered list of {"modId", "name"} dicts currently in AMP's Load Mods field."""
    return [{"modId": m.group(1), "name": m.group(2)}
            for m in MOD_ENTRY_RE.finditer(mods_value or "")]


def render_mods(entries):
    return ",\n".join(
        f'{{ "modId": "{e["modId"]}", "name": "{e["name"]}" }}' for e in entries
    )


def sync_mods_for_catalog(current_mods_value, catalog):
    """Keeps every eligible catalog map's mod in the Load Mods list (so
    players can join any map that's currently votable, not just whichever
    one is live right now) while leaving non-catalog mods -- weapon packs,
    ACE addons, whatever the deployer manages by hand in AMP -- untouched.
    Call this whenever the catalog changes (add/remove terrain); map-push
    itself doesn't need to touch the mods list at all."""
    current = parse_mods(current_mods_value)
    catalog_mod_ids = {m["modId"] for m in catalog if m.get("modId")}
    base = [e for e in current if e["modId"] not in catalog_mod_ids]

    seen, eligible = set(), []
    for m in catalog:
        if m.get("eligible") and m.get("modId") and m["modId"] not in seen:
            seen.add(m["modId"])
            eligible.append({"modId": m["modId"], "name": m["modName"]})

    return render_mods(base + eligible)


def push_map(amp, panel_session, instance_session, server_cfg, winner):
    """Stops the server, points CustomMission at `winner`, restarts it.
    Assumes the Load Mods list is already in sync (see
    sync_mods_for_catalog, run from add/remove terrain) -- push only needs
    to flip which mission is active."""
    instance_id = server_cfg["instance_id"]
    amp.stop_instance(panel_session, instance_id)
    _wait_stopped(amp, panel_session, instance_id)
    amp.set_config(instance_id, instance_session,
                    "Meta.GenericModule.CustomMission", winner["missionConf"])
    amp.start_instance(panel_session, instance_id)


def rotate_faction(amp, panel_session, instance_session, server_cfg, profile):
    """Stops the server, picks a new compatible player/occupying faction
    pair from `profile`'s compatibility table, writes it, restarts it.
    Returns (player, occupying)."""
    instance_id = server_cfg["instance_id"]
    node = profile["node"]
    player_field = profile["fields"]["player"]
    occupying_field = profile["fields"]["occupying"]
    compat = profile["compatibility"]

    occupying = random.choice(list(compat.keys()))
    player = random.choice(compat[occupying])

    amp.stop_instance(panel_session, instance_id)
    _wait_stopped(amp, panel_session, instance_id)

    current = amp.get_config(instance_id, instance_session, node)
    updated = _set_field(current, player_field, player)
    updated = _set_field(updated, occupying_field, occupying)
    amp.set_config(instance_id, instance_session, node, updated)

    amp.start_instance(panel_session, instance_id)
    return player, occupying


def _set_field(text, field_name, value):
    pattern = re.compile(r'"' + re.escape(field_name) + r'"\s*:\s*"[^"]*"')
    replacement = f'"{field_name}": "{value}"'
    new_text, n = pattern.subn(replacement, text or "", count=1)
    if n != 1:
        raise AMPError(f'expected exactly one "{field_name}" field, found {n}')
    return new_text


def _wait_stopped(amp, panel_session, instance_id, timeout=60):
    """StopInstance returns once the stop is *requested*, not once the
    process has actually exited -- writing config while it's still live
    risks the running server overwriting our edit on its own shutdown
    save. Poll ADSModule.GetInstances (the same `Running` flag the status
    dashboard already trusts) until AMP reports it stopped."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        instances = amp.get_instances(panel_session)
        inst = next((i for i in instances if i.get("InstanceName") == instance_id), None)
        if inst is not None and not inst.get("Running", False):
            return
        time.sleep(1)
    raise AMPError(f"{instance_id} did not report stopped within {timeout}s")
