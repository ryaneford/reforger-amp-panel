import datetime
import hashlib
import os
import re
import sqlite3
import sys
import threading
import time
import uuid
from functools import wraps

import a2s
from flask import Flask, jsonify, redirect, render_template, request, session

import actions
from amp_client import AMPClient, AMPError
from config import Config, ConfigError

try:
    cfg = Config()
except ConfigError as e:
    print(f"ERROR: {e}", file=sys.stderr)
    sys.exit(1)

app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY", "dev-insecure-change-me")

amp = AMPClient(cfg.amp_url)

DATA_DIR = os.environ.get("DATA_DIR", "data")
DB_PATH = os.path.join(DATA_DIR, "votes.db")
VOTE_SALT = os.environ.get("VOTE_SALT", "change-me")

MAX_EVENTS = 8
_JOIN_RE = re.compile(r"Player #\S+ (.+?) \(.+?\) connected")
_LEAVE_RE = re.compile(r"Player #\S+ (.+?) disconnected")
_ROUND_RE = re.compile(r"ENGINE\s*: Game successfully created")

status_cache = {}
event_log = {}

jobs = {}
jobs_lock = threading.Lock()

# ── Vote DB ──────────────────────────────────────────────────────────────────


def init_vote_db():
    os.makedirs(DATA_DIR, exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS map_votes (
            server     TEXT NOT NULL,
            cycle_id   TEXT NOT NULL,
            voter_hash TEXT NOT NULL,
            map_id     TEXT NOT NULL,
            created_at REAL NOT NULL,
            PRIMARY KEY (server, cycle_id, voter_hash)
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS map_polls (
            server         TEXT PRIMARY KEY,
            current_map    TEXT,
            cycle_id       TEXT NOT NULL DEFAULT '1',
            last_resolved  TEXT,
            last_result    TEXT
        )
    """)
    conn.commit()
    conn.close()


def voter_hash(ip):
    return hashlib.sha256(f"{VOTE_SALT}:{ip}".encode()).hexdigest()


def get_poll(server_key):
    conn = sqlite3.connect(DB_PATH)
    row = conn.execute(
        "SELECT current_map, cycle_id, last_resolved, last_result FROM map_polls WHERE server = ?",
        (server_key,),
    ).fetchone()
    conn.close()
    if not row:
        return {"current_map": None, "cycle_id": "1", "last_resolved": None, "last_result": None}
    return {"current_map": row[0], "cycle_id": row[1], "last_resolved": row[2], "last_result": row[3]}


def set_poll(server_key, current_map, cycle_id, result_text):
    conn = sqlite3.connect(DB_PATH)
    conn.execute(
        """INSERT INTO map_polls (server, current_map, cycle_id, last_resolved, last_result)
           VALUES (?, ?, ?, ?, ?)
           ON CONFLICT(server) DO UPDATE SET
             current_map = excluded.current_map, cycle_id = excluded.cycle_id,
             last_resolved = excluded.last_resolved, last_result = excluded.last_result""",
        (server_key, current_map, cycle_id, time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime()), result_text),
    )
    conn.commit()
    conn.close()


def get_map_tally(server, cycle_id):
    conn = sqlite3.connect(DB_PATH)
    rows = conn.execute(
        "SELECT map_id, COUNT(*) FROM map_votes WHERE server = ? AND cycle_id = ? GROUP BY map_id",
        (server, cycle_id),
    ).fetchall()
    conn.close()
    return dict(rows)


def get_voter_map_choice(server, cycle_id, vhash):
    conn = sqlite3.connect(DB_PATH)
    row = conn.execute(
        "SELECT map_id FROM map_votes WHERE server = ? AND cycle_id = ? AND voter_hash = ?",
        (server, cycle_id, vhash),
    ).fetchone()
    conn.close()
    return row[0] if row else None


def cast_map_vote(server, cycle_id, vhash, map_id):
    conn = sqlite3.connect(DB_PATH)
    conn.execute(
        "INSERT OR REPLACE INTO map_votes (server, cycle_id, voter_hash, map_id, created_at) "
        "VALUES (?, ?, ?, ?, ?)",
        (server, cycle_id, vhash, map_id, time.time()),
    )
    conn.commit()
    conn.close()


init_vote_db()

# ── Public status polling (a dedicated read-only AMP account, not any admin's) ─


class StatusPoller:
    def __init__(self):
        self.panel_session = None
        self.instance_sessions = {}
        self.lock = threading.Lock()

    def _login(self):
        if not cfg.status_bot_username:
            return None
        try:
            self.panel_session = amp.login(cfg.status_bot_username, cfg.status_bot_password)
        except AMPError:
            self.panel_session = None
        return self.panel_session

    def _instance_session(self, instance_id, force=False):
        with self.lock:
            if not force and instance_id in self.instance_sessions:
                return self.instance_sessions[instance_id]
        if not self.panel_session and not self._login():
            return None
        try:
            sess = amp.instance_login(self.panel_session, instance_id,
                                       cfg.status_bot_username, cfg.status_bot_password)
        except AMPError:
            sess = None
        if sess:
            with self.lock:
                self.instance_sessions[instance_id] = sess
        return sess

    def get_instances(self):
        if not self.panel_session and not self._login():
            return []
        try:
            return amp.get_instances(self.panel_session)
        except AMPError:
            if self._login():
                try:
                    return amp.get_instances(self.panel_session)
                except AMPError:
                    return []
            return []

    def get_updates(self, instance_id):
        sess = self._instance_session(instance_id)
        if not sess:
            return {}
        try:
            return amp.get_updates(instance_id, sess)
        except AMPError:
            sess = self._instance_session(instance_id, force=True)
            if not sess:
                return {}
            try:
                return amp.get_updates(instance_id, sess)
            except AMPError:
                return {}

    def get_user_list(self, instance_id):
        sess = self._instance_session(instance_id)
        if not sess:
            return []
        try:
            return amp.get_user_list(instance_id, sess)
        except AMPError:
            sess = self._instance_session(instance_id, force=True)
            if not sess:
                return []
            try:
                return amp.get_user_list(instance_id, sess)
            except AMPError:
                return []


poller = StatusPoller()


def parse_events(console_entries, existing):
    new = []
    for entry in console_entries:
        content = entry.get("Contents", "")
        try:
            ts = datetime.datetime.fromisoformat(
                entry.get("Timestamp", "").replace("Z", "+00:00")
            ).timestamp()
        except (ValueError, TypeError):
            ts = time.time()

        m = _JOIN_RE.search(content)
        if m:
            new.append({"type": "join", "name": m.group(1).strip(), "ts": ts})
            continue
        m = _LEAVE_RE.search(content)
        if m:
            new.append({"type": "leave", "name": m.group(1).strip(), "ts": ts})
            continue
        if _ROUND_RE.search(content):
            new.append({"type": "round", "name": None, "ts": ts})

    seen, merged = set(), []
    for e in sorted(existing + new, key=lambda x: x["ts"], reverse=True):
        key = (e["type"], e["name"], round(e["ts"]))
        if key not in seen:
            seen.add(key)
            merged.append(e)
    return merged[:MAX_EVENTS]


def query_a2s(host, port):
    if not host or not port:
        return None, None, None
    try:
        info = a2s.info((host, port), timeout=3)
        return info.player_count, info.max_players, info.map_name
    except Exception:
        return None, None, None


def parse_uptime(uptime_str):
    try:
        parts = uptime_str.split(":")
        d, h, m = int(parts[0]), int(parts[1]), int(parts[2])
        if d > 0:
            return f"{d}d {h}h {m}m"
        if h > 0:
            return f"{h}h {m}m"
        return f"{m}m"
    except (ValueError, IndexError):
        return uptime_str


def refresh_loop():
    while True:
        try:
            instances = poller.get_instances()
            # AMP's own instance_id (used everywhere else, incl. the
            # ADSModule/Servers/{instance_id}/API/... path) is InstanceName,
            # not InstanceID -- InstanceID is an internal GUID.
            inst_map = {i["InstanceName"]: i for i in instances}

            for srv in cfg.servers:
                inst = inst_map.get(srv["instance_id"], {})
                running = inst.get("Running", False)

                players, max_p, map_name, uptime = 0, srv.get("max_players"), None, None
                if running:
                    updates = poller.get_updates(srv["instance_id"])
                    status = updates.get("Status", {})
                    metrics = status.get("Metrics", {})

                    raw_uptime = status.get("Uptime", "")
                    if raw_uptime:
                        uptime = parse_uptime(raw_uptime)

                    console_entries = updates.get("ConsoleEntries", [])
                    event_log[srv["instance_id"]] = parse_events(
                        console_entries, event_log.get(srv["instance_id"], [])
                    )

                    players = metrics.get("Active Users", {}).get("RawValue", 0)

                    a2s_host = srv.get("a2s_host") or srv.get("connect_ip")
                    p, m, n = query_a2s(a2s_host, srv.get("a2s_port"))
                    if p is not None:
                        players, max_p, map_name = p, (m or max_p), n

                    user_list = poller.get_user_list(srv["instance_id"])
                    if len(user_list) > players:
                        players = len(user_list)
                else:
                    user_list = []

                status_cache[srv["instance_id"]] = {
                    "running": running, "players": players, "max_players": max_p,
                    "map_name": map_name, "uptime": uptime, "user_list": user_list,
                    "events": event_log.get(srv["instance_id"], []), "updated": time.time(),
                }
        except Exception as e:
            print(f"refresh_loop error: {e}", file=sys.stderr)
        time.sleep(30)


threading.Thread(target=refresh_loop, daemon=True).start()

# ── Vote helpers ─────────────────────────────────────────────────────────────


def get_server_vote_context(server_key):
    srv = cfg.server_by_key(server_key)
    catalog = {m["id"]: m for m in cfg.load_map_catalog()}
    poll = get_poll(server_key)
    cycle = poll["cycle_id"]
    tally = get_map_tally(server_key, cycle)
    vhash = voter_hash(request.remote_addr or "")
    voted_for = get_voter_map_choice(server_key, cycle, vhash)
    current_map_id = poll["current_map"]
    candidates = [
        {**m, "votes": tally.get(m["id"], 0)}
        for m in catalog.values()
        if m.get("eligible") and m["id"] != current_map_id
    ]
    candidates.sort(key=lambda c: c["votes"], reverse=True)
    return {
        "server_key": server_key, "label": srv.get("label", server_key.upper()) if srv else server_key.upper(),
        "current_map": catalog.get(current_map_id), "candidates": candidates,
        "voted_for": voted_for, "cycle_id": cycle,
        "last_resolved": poll["last_resolved"], "last_result": poll["last_result"],
    }


def get_vote_contexts():
    return {key: get_server_vote_context(key) for key in cfg.server_keys()}


# ── Auth ─────────────────────────────────────────────────────────────────────


def require_admin(f):
    @wraps(f)
    def wrapper(*args, **kwargs):
        if not session.get("admin_user") or not session.get("panel_session"):
            return redirect("/admin/login")
        return f(*args, **kwargs)
    return wrapper


def admin_amp_session_for(server_key):
    """The logged-in admin's own instance session for this server, or None
    if they don't have one (login failed for it -- most likely they lack
    AMP permission on that instance). Actions always run as the admin who
    clicked the button, never a shared service account."""
    srv = cfg.server_by_key(server_key)
    if not srv:
        return None, None
    inst_sessions = session.get("instance_sessions", {})
    return srv, inst_sessions.get(srv["instance_id"])


# ── Public routes ────────────────────────────────────────────────────────────


@app.route("/")
def index():
    servers = []
    for s in cfg.servers:
        status = status_cache.get(s["instance_id"], {
            "running": False, "players": 0, "max_players": s.get("max_players"),
            "map_name": None, "uptime": None, "user_list": [], "events": [],
        })
        servers.append({**s, **status})
    return render_template("index.html", site_name=cfg.site_name, servers=servers,
                            votes=get_vote_contexts())


@app.route("/api/status")
def api_status():
    catalog = {m["id"]: m for m in cfg.load_map_catalog()}
    result = {}
    for s in cfg.servers:
        entry = dict(status_cache.get(s["instance_id"], {"running": False}))
        poll = get_poll(s["server_key"])
        cur = catalog.get(poll["current_map"])
        entry["server_key"] = s["server_key"]
        entry["current_map_name"] = cur["name"] if cur else None
        result[s["instance_id"]] = entry
    return jsonify(result)


@app.route("/vote")
def vote_page():
    return render_template("vote.html", site_name=cfg.site_name, votes=get_vote_contexts())


@app.route("/config")
def config_page():
    return render_template("config.html", site_name=cfg.site_name, servers=cfg.servers,
                            votes=get_vote_contexts(), catalog=cfg.load_map_catalog())


@app.route("/api/map-vote", methods=["POST"])
def api_map_vote():
    body = request.get_json(silent=True) or {}
    server_key = body.get("server", "")
    map_id = body.get("map_id", "")
    if server_key not in cfg.server_keys():
        return jsonify({"error": "invalid server"}), 400
    poll = get_poll(server_key)
    catalog_ids = {m["id"] for m in cfg.load_map_catalog() if m.get("eligible")}
    if map_id not in catalog_ids or map_id == poll["current_map"]:
        return jsonify({"error": "invalid map_id"}), 400
    cycle = poll["cycle_id"]
    vhash = voter_hash(request.remote_addr or "")
    cast_map_vote(server_key, cycle, vhash, map_id)
    return jsonify({
        "ok": True, "tally": get_map_tally(server_key, cycle),
        "voted_for": get_voter_map_choice(server_key, cycle, vhash),
    })


@app.route("/api/map-tally")
def api_map_tally():
    server_key = request.args.get("server", "")
    if server_key not in cfg.server_keys():
        return jsonify({"error": "invalid server"}), 400
    poll = get_poll(server_key)
    return jsonify({"cycle": poll["cycle_id"], "tally": get_map_tally(server_key, poll["cycle_id"])})


# ── Admin auth ───────────────────────────────────────────────────────────────


@app.route("/admin/login", methods=["GET", "POST"])
def admin_login():
    if session.get("admin_user"):
        return redirect("/admin/")
    error = None
    if request.method == "POST":
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")
        try:
            panel_session = amp.login(username, password)
        except AMPError as e:
            error = f"Could not reach AMP: {e}"
            panel_session = None
        if panel_session:
            instance_sessions = {}
            for srv in cfg.servers:
                try:
                    sess = amp.instance_login(panel_session, srv["instance_id"], username, password)
                except AMPError:
                    sess = None
                if sess:
                    instance_sessions[srv["instance_id"]] = sess
            session["admin_user"] = username
            session["panel_session"] = panel_session
            session["instance_sessions"] = instance_sessions
            return redirect("/admin/")
        elif not error:
            error = "Invalid AMP username or password."
    return render_template("admin_login.html", site_name=cfg.site_name, error=error)


@app.route("/admin/logout")
def admin_logout():
    session.clear()
    return redirect("/")


@app.route("/admin/")
@require_admin
def admin_dashboard():
    catalog = cfg.load_map_catalog()
    eligible_maps = [m for m in catalog if m.get("eligible")]
    custom_maps = [m for m in catalog if m.get("modId")]
    cat_by_id = {m["id"]: m for m in catalog}

    server_info = []
    active_map_ids = set()
    for srv in cfg.servers:
        poll = get_poll(srv["server_key"])
        cur = cat_by_id.get(poll["current_map"])
        if poll["current_map"]:
            active_map_ids.add(poll["current_map"])
        has_access = srv["instance_id"] in session.get("instance_sessions", {})
        server_info.append({
            **srv, "current_map_name": cur["name"] if cur else "unknown",
            "current_map_id": poll["current_map"], "last_result": poll["last_result"] or "—",
            "has_access": has_access,
        })

    return render_template(
        "admin.html", site_name=cfg.site_name, user=session["admin_user"],
        server_info=server_info, eligible_maps=eligible_maps,
        custom_maps=custom_maps, active_map_ids=active_map_ids,
    )


# ── Admin actions (async jobs, run in-process against AMP's API) ─────────────


def _new_job(fn, *args):
    jid = uuid.uuid4().hex[:10]
    with jobs_lock:
        jobs[jid] = {"status": "running", "output": "", "error": "",
                     "started": time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime())}

    def runner():
        try:
            out = fn(*args)
            result = {"status": "done", "output": out or "", "error": ""}
        except Exception as e:
            result = {"status": "error", "output": "", "error": str(e)}
        with jobs_lock:
            jobs[jid].update(result)

    threading.Thread(target=runner, daemon=True).start()
    return jid


def _do_map_push(panel_session, server_key, instance_session, map_id):
    srv = cfg.server_by_key(server_key)
    catalog = {m["id"]: m for m in cfg.load_map_catalog()}
    winner = catalog.get(map_id)
    if not winner or not winner.get("eligible"):
        raise AMPError(f"map_id '{map_id}' not in catalog or not eligible")
    actions.push_map(amp, panel_session, instance_session, srv, winner)
    poll = get_poll(server_key)
    new_cycle = str(int(poll["cycle_id"]) + 1)
    set_poll(server_key, map_id, new_cycle, f"admin push: {winner['name']}")
    return f"{server_key} is now running {winner['name']}"


def _do_rotate(panel_session, server_key, instance_session):
    srv = cfg.server_by_key(server_key)
    profile = cfg.rotation_profile(srv.get("rotation_profile"))
    if not profile:
        raise AMPError(f"{server_key} has no rotation_profile configured")
    player, occupying = actions.rotate_faction(amp, panel_session, instance_session, srv, profile)
    return f"{server_key} rotated -- player={player}, occupying={occupying}"


@app.route("/admin/api/map-push", methods=["POST"])
@require_admin
def admin_api_map_push():
    body = request.get_json(silent=True) or {}
    server_key = body.get("server")
    map_id = body.get("map_id", "").strip()
    if server_key not in cfg.server_keys() or not map_id:
        return jsonify({"error": "server and map_id required"}), 400
    srv, inst_session = admin_amp_session_for(server_key)
    if not inst_session:
        return jsonify({"error": "no AMP access to this instance for your account"}), 403
    jid = _new_job(_do_map_push, session["panel_session"], server_key, inst_session, map_id)
    return jsonify({"job_id": jid})


@app.route("/admin/api/rotate", methods=["POST"])
@require_admin
def admin_api_rotate():
    body = request.get_json(silent=True) or {}
    server_key = body.get("server")
    if server_key not in cfg.server_keys():
        return jsonify({"error": "invalid server"}), 400
    srv, inst_session = admin_amp_session_for(server_key)
    if not inst_session:
        return jsonify({"error": "no AMP access to this instance for your account"}), 403
    jid = _new_job(_do_rotate, session["panel_session"], server_key, inst_session)
    return jsonify({"job_id": jid})


@app.route("/admin/api/job/<job_id>")
@require_admin
def admin_api_job(job_id):
    with jobs_lock:
        job = dict(jobs.get(job_id, {}))
    return jsonify(job or {"error": "job not found"}), (200 if job else 404)


@app.route("/admin/api/add-terrain", methods=["POST"])
@require_admin
def admin_api_add_terrain():
    body = request.get_json(silent=True) or {}
    mod_id = body.get("mod_id", "").strip().upper()
    scenario = body.get("scenario", "").strip()
    name = body.get("name", "").strip()
    mod_name = body.get("mod_name", "").strip()

    if not re.match(r'^[0-9A-F]{16}$', mod_id):
        return jsonify({"error": "Mod ID must be exactly 16 hex characters"}), 400
    if not re.match(r'^\{[0-9A-Fa-f]+\}.+\.conf$', scenario, re.IGNORECASE):
        return jsonify({"error": "Scenario path must be {GUID}path/to/file.conf"}), 400
    if not name or not mod_name:
        return jsonify({"error": "Display name and mod name are required"}), 400

    slug = re.sub(r'[^a-z0-9]+', '-', name.lower()).strip('-')
    if not slug:
        return jsonify({"error": "Cannot generate a slug from that display name"}), 400

    catalog = cfg.load_map_catalog()
    if slug in {m["id"] for m in catalog}:
        return jsonify({"error": f"A map with slug '{slug}' already exists"}), 409
    dup = next((m for m in catalog if m.get("modId") == mod_id), None)
    if dup:
        return jsonify({"error": f"Mod ID already in catalog as \"{dup['name']}\""}), 409

    new_entry = {"id": slug, "name": name, "missionConf": scenario,
                 "modId": mod_id, "modName": mod_name, "eligible": True}
    catalog.append(new_entry)
    cfg.write_map_catalog(catalog)
    _sync_mods_everywhere(catalog)
    return jsonify({"ok": True, "map": new_entry})


@app.route("/admin/api/remove-terrain", methods=["POST"])
@require_admin
def admin_api_remove_terrain():
    body = request.get_json(silent=True) or {}
    map_id = body.get("map_id", "").strip()
    if not map_id:
        return jsonify({"error": "map_id required"}), 400

    catalog = cfg.load_map_catalog()
    target = next((m for m in catalog if m["id"] == map_id), None)
    if not target:
        return jsonify({"error": f"Map '{map_id}' not found"}), 404
    if not target.get("modId"):
        return jsonify({"error": "Cannot remove built-in terrain"}), 400

    active_on = [s["label"] for s in cfg.servers
                 if get_poll(s["server_key"])["current_map"] == map_id]
    if active_on:
        return jsonify({"error": f"Cannot remove — currently active on {', '.join(active_on)}"}), 409

    catalog = [m for m in catalog if m["id"] != map_id]
    cfg.write_map_catalog(catalog)
    _sync_mods_everywhere(catalog)
    return jsonify({"ok": True, "removed": target["name"]})


def _sync_mods_everywhere(catalog):
    """Push the updated Load Mods list to every server this admin has
    access to. Best-effort: a server the admin can't reach right now just
    doesn't get updated (it'll catch up next time someone with access
    saves the catalog, or on their own next map push)."""
    inst_sessions = session.get("instance_sessions", {})
    for srv in cfg.servers:
        inst_session = inst_sessions.get(srv["instance_id"])
        if not inst_session:
            continue
        try:
            current = amp.get_config(srv["instance_id"], inst_session, "Meta.GenericModule.mods")
            updated = actions.sync_mods_for_catalog(current, catalog)
            if updated != current:
                amp.set_config(srv["instance_id"], inst_session, "Meta.GenericModule.mods", updated)
        except AMPError as e:
            print(f"mods sync failed for {srv['instance_id']}: {e}", file=sys.stderr)


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=3000, debug=False)
