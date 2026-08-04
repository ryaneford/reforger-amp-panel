# Reforger AMP Panel

A self-hosted status page, map-vote system, and admin panel for Arma Reforger
servers managed by [CubeCoders AMP](https://cubecoders.com/AMP). Built for
communities running Generic-Module Reforger instances (the standard way AMP
hosts Reforger dedicated servers today).

Log in is your own AMP username and password. This app never stores a
password or maintains its own user list -- every admin action runs under the
logged-in admin's own AMP session, so whatever your AMP account is permitted
to do in AMP is exactly what you're permitted to do here.

Every privileged action -- pushing a map, rotating factions, starting/
stopping an instance -- goes through AMP's own REST API
(`Core.GetConfig`/`SetConfig`, `ADSModule.Start/StopInstance`). There is no
SSH, no root daemon, and no filesystem access to the machine AMP runs on
anywhere in this codebase. That means this app can run anywhere with HTTPS
access to your AMP panel -- it doesn't need to be installed next to AMP.

## Screenshots

| | |
|---|---|
| ![Status page](docs/screenshots/status.jpg) | ![Map vote](docs/screenshots/vote.jpg) |
| ![Config page](docs/screenshots/config.jpg) | ![Admin login](docs/screenshots/admin-login.jpg) |

![Admin panel](docs/screenshots/admin-panel.jpg)

*(Shown with placeholder demo data, not a real deployment.)*

## Features

- **Public status page** -- live player count, current map, uptime, recent
  join/leave/round events, per-instance connect info.
- **Map vote** -- players vote for the next map from your configured pool;
  the leader gets pushed when you resolve the cycle.
- **Admin panel** (AMP-authenticated):
  - Push Map -- immediately swap a server's active map/scenario.
  - Rotate Factions -- pick a new compatible faction pair from a
    config-driven compatibility table (see `profiles/`), for game
    modes like Escapists that use `missionHeader`'s player/occupying
    faction fields. Optional per server.
  - Add/Remove Terrain -- manage the workshop-map catalog; keeps the
    instance's Load Mods list in sync with whatever's currently votable.

## How it's structured

- `amp_client.py` -- thin wrapper around AMP's REST API (login, instance
  login, GetConfig/SetConfig, Start/StopInstance).
- `actions.py` -- the actual map-push and faction-rotate logic, built purely
  on `amp_client` calls.
- `config.py` -- loads `data/servers.yaml` (your AMP URL, which instances to
  expose, connect info) and `profiles/*.yaml` (rotation compatibility
  tables) -- nothing about your specific community is hardcoded.
- `app.py` -- the Flask app: routes, AMP-native auth, the public vote/status
  pages, and the async job runner for push/rotate actions.

## Setup

1. **Create an AMP account per admin** (or reuse existing ones) with
   whatever instance permissions they should have in this tool -- AMP's own
   permission system is the authorization boundary. Optionally create a
   read-only account for the public status page (`status_bot` in config) so
   it can poll without any admin needing to be logged in.

2. **Copy the example config:**
   ```bash
   cp data/servers.example.yaml data/servers.yaml
   cp data/map_catalog.example.json data/map_catalog.json
   cp .env.example .env
   ```
   Fill in `data/servers.yaml` with your AMP URL and instance names (from
   AMP's own instance list -- the `InstanceName`, e.g. `eascape0101`, not
   the internal GUID). Fill in `data/map_catalog.json` with your maps --
   `missionConf`/`modId`/`modName` values come from AMP's own "Custom
   Mission/Scenario Name" and "Load Mods" fields (or Workbench). Generate a
   real `SECRET_KEY` and `VOTE_SALT` in `.env`.

3. **If you want faction rotation**, either use `profiles/escapists.yaml`
   as-is (a real-world working Escapists compatibility table) or copy it
   and adjust `compatibility` for your own mod/game mode, then set
   `rotation_profile: <your-profile-name>` on the relevant server(s) in
   `servers.yaml`. Rotation is entirely optional -- omit `rotation_profile`
   on a server to hide that button for it.

4. **Run it** with the published image ([`ryaneford/reforger-amp-panel`](https://hub.docker.com/r/ryaneford/reforger-amp-panel) on Docker Hub) --
   `compose.yaml` is already wired to pull it and will refuse to start if
   `SECRET_KEY`/`VOTE_SALT` aren't set in `.env`:
   ```bash
   docker compose up -d
   ```
   To build your own image from source instead (e.g. if you modified
   `profiles/` and want that baked in rather than using the shipped
   reference Escapists profile):
   ```bash
   docker build -t reforger-amp-panel:local .
   # then point compose.yaml's `image:` at reforger-amp-panel:local
   ```
   or run it without Docker at all:
   ```bash
   python3 -m venv .venv && source .venv/bin/activate
   pip install -r requirements.txt
   python3 app.py
   ```

## Known limitations (v1)

- One shared map catalog across all configured servers -- if you want
  different servers to vote on completely different map pools, that's not
  supported yet.
- Config is a YAML file you edit by hand, not a setup wizard. Fine for a
  self-hosted single-community deployment; a proper first-run UI (point at
  your AMP, pick instances from `GetInstances`) would be a good v2.
- AMP session IDs are cached in the signed Flask cookie session. Works fine
  for a handful of instances; a deployment with many instances per admin
  should move this server-side.
- Permission enforcement has been verified with one real limited-permission
  AMP account (no instance access granted -- correctly denied at instance
  login, and the admin API routes independently return 403 even when called
  directly, not just hidden in the UI). Not yet tested with an account that
  has *partial* access (e.g. permitted on one instance but not another) --
  worth confirming that case behaves the same way before relying on it for
  a multi-instance deployment with mixed per-admin permissions.

## License

MIT -- see `LICENSE`.
