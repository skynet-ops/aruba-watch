"""Aruba AP rxf0ovfl watcher: web dashboard + REST API + scheduler.

    python app.py -c config.yaml
"""
import argparse
import functools
import logging
import os
import time
from concurrent.futures import ThreadPoolExecutor

import yaml
from flask import Flask, Response, jsonify, render_template, request

from central import CentralClient, MockCentral, NewCentralClient
from collector import Collector
from db import DB
import settings as st
from notify import Archiver, Mailer

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")


TOKEN_FILE = "token.json"


def make_client(cfg):
    if cfg.get("mode") == "mock":
        return MockCentral(cfg)
    if (cfg.get("platform") or "classic") == "new":
        return NewCentralClient(cfg.get("new_central") or {})
    return CentralClient(cfg["central"], token_file=TOKEN_FILE)


TARGET_KEYS = {"mock": "mock_sites", "classic": "classic_groups", "new": "new_central_sites"}


def target_key(cfg):
    return TARGET_KEYS["mock" if cfg.get("mode") == "mock" else (cfg.get("platform") or "classic")]


def create_app(cfg, config_path=None):
    db = DB(cfg.get("database", "aruba_watch.db"))
    client = make_client(cfg)
    col = Collector(cfg, db, client)
    col.last_cycle = db.kv_last_cycle()
    jobs = ThreadPoolExecutor(max_workers=cfg["collector"].get("workers", 5))

    try:
        n = col.archiver.backfill()
        if n:
            logging.info("saved %d earlier output(s) to %s", n, os.path.abspath(col.archiver.folder))
    except Exception as e:
        logging.warning("could not back-fill outputs folder: %s", e)

    if not db.list_sets():
        for cs in cfg.get("command_sets", []):
            db.save_set(cs["name"], cs.get("description", ""), cs["commands"])

    app = Flask(__name__)
    web = cfg.get("web", {})

    def auth(f):
        @functools.wraps(f)
        def wrapper(*a, **kw):
            if web.get("username"):
                au = request.authorization
                if not au or au.username != web["username"] or au.password != web.get("password"):
                    return Response("auth required", 401, {"WWW-Authenticate": 'Basic realm="aruba-watch"'})
            return f(*a, **kw)
        return wrapper

    @app.get("/")
    @auth
    def index():
        return render_template("dashboard.html")

    @app.get("/healthz")
    def healthz():  # no auth: for Docker/k8s/monitoring probes
        ok, problems = col.health()
        return jsonify(ok=ok, problems=problems, last_cycle=col.last_cycle), (200 if ok else 503)

    @app.post("/api/test-email")
    @auth
    def test_email():
        if not col.mailer.enabled:
            return jsonify(ok=False, error="e-mail is disabled or has no recipients in config.yaml"), 400
        ok = col.mailer.send("Test message", "aruba-watch can send e-mail. Reboot notifications will arrive like this.",
                             sync=True)
        return jsonify(ok=ok, error=None if ok else "send failed - see Events tab")

    @app.get("/api/status")
    @auth
    def status():
        c, r = cfg["collector"], cfg["remediation"]
        sel = (cfg.get("targets") or {}).get(target_key(cfg), [])
        return jsonify(mode=cfg.get("mode"), platform=cfg.get("platform", "classic"),
                       target_kind=col.client.target_kind, targets=[t["name"] for t in sel], attribute=c["attribute"].get("name"),
                       band=c["attribute"].get("band"), interval_minutes=c["interval_minutes"],
                       consecutive_increases=c.get("consecutive_increases", 3),
                       dry_run=r.get("dry_run", True), email=col.mailer.enabled,
                       outputs_folder=os.path.abspath(col.archiver.folder) if col.archiver.enabled else None, last_cycle=col.last_cycle, next_cycle=col.next_cycle,
                       running=col.cycle_lock.locked())

    @app.get("/api/aps")
    @auth
    def aps():
        rows = db.q("SELECT * FROM aps WHERE state != 'UNTARGETED' ORDER BY name")
        radios = {}
        for r in db.radio_states():
            radios.setdefault(r["serial"], []).append(r)
        n = cfg["collector"].get("history_points", 12)
        for a in rows:
            a["radios"] = radios.get(a["serial"], [])
            a["history"] = db.history(a["serial"], n)
        return jsonify(rows)

    @app.get("/api/events")
    @auth
    def events():
        return jsonify(db.q("SELECT * FROM events ORDER BY id DESC LIMIT ?", (int(request.args.get("limit", 200)),)))

    @app.post("/api/poll-now")
    @auth
    def poll_now():
        jobs.submit(col.poll_cycle)
        return jsonify(ok=True)

    @app.post("/api/aps/<serial>/reboot")
    @auth
    def reboot(serial):
        try:
            sent = col.manual_reboot(serial)
            return jsonify(ok=True, sent=sent, dry_run=not sent)
        except Exception as e:
            return jsonify(ok=False, error=str(e)), 500

    @app.post("/api/aps/<serial>/reset")
    @auth
    def reset(serial):
        db.reset_streaks(serial)
        db.update_ap(serial, streak=0, state="OK", last_reboot_ts=None, note="reset by operator")
        db.event(serial, "RESET", "state reset from dashboard")
        return jsonify(ok=True)

    # ---------- command repository ----------
    @app.get("/api/command-sets")
    @auth
    def sets():
        return jsonify(db.list_sets())

    @app.post("/api/command-sets")
    @auth
    def create_set():
        b = request.get_json(force=True)
        if not b.get("name") or not b.get("commands"):
            return jsonify(error="name and commands are required"), 400
        try:
            return jsonify(id=db.save_set(b["name"], b.get("description", ""), b["commands"]))
        except Exception as e:
            return jsonify(error=str(e)), 400

    @app.put("/api/command-sets/<int:set_id>")
    @auth
    def update_set(set_id):
        b = request.get_json(force=True)
        db.save_set(b["name"], b.get("description", ""), b["commands"], set_id)
        return jsonify(ok=True)

    @app.delete("/api/command-sets/<int:set_id>")
    @auth
    def delete_set(set_id):
        db.delete_set(set_id)
        return jsonify(ok=True)

    @app.post("/api/command-sets/<int:set_id>/run")
    @auth
    def run_set(set_id):
        cs = db.get_set(set_id)
        serials = (request.get_json(force=True) or {}).get("serials") or []
        if not cs or not serials:
            return jsonify(error="unknown set or no APs selected"), 400
        for s in serials:
            jobs.submit(col.run_set, s, cs["name"], "manual")
        db.event(None, "RUN", f"'{cs['name']}' started on {len(serials)} AP(s)")
        return jsonify(ok=True, queued=len(serials))

    @app.get("/api/catalog")
    @auth
    def catalog():
        try:
            return jsonify(col.client.command_catalog())
        except Exception as e:
            return jsonify(error=str(e)), 500

    # ---------- settings (GUI) ----------
    @app.get("/api/settings")
    @auth
    def get_settings():
        return jsonify(settings=st.public_view(cfg), sets=[x["name"] for x in db.list_sets()],
                       config_path=os.path.abspath(config_path) if config_path else None)

    @app.post("/api/settings")
    @auth
    def save_settings():
        new, changed, errors = st.merge(cfg, request.get_json(force=True))
        if errors:
            return jsonify(ok=False, errors=errors), 400
        if not changed:
            return jsonify(ok=True, changed=[])
        st.save(new, config_path)
        tokens_changed = any(p in changed for p in st.TOKEN_FIELDS)
        central_changed = any(p in ("mode", "platform") or p.startswith(("central.", "new_central.")) for p in changed)
        if tokens_changed and os.path.exists(TOKEN_FILE):
            os.remove(TOKEN_FILE)   # newly pasted tokens replace the auto-refreshed pair
        old_interval = cfg["collector"].get("interval_minutes", 120)
        st.replace_in_place(cfg, new)
        if central_changed:
            col.client = make_client(cfg)
            col._radio_cache.clear()
        col.archiver = Archiver(cfg.get("outputs"), db)
        col.archiver.backfill()
        col.mailer = Mailer(cfg.get("email"), db, cfg["collector"]["attribute"].get("name", "counter"))
        if cfg["collector"].get("interval_minutes", 120) != old_interval and col.next_cycle:
            col.next_cycle = max((col.last_cycle or time.time()) + cfg["collector"]["interval_minutes"] * 60,
                                 time.time() + 5)
        db.event(None, "SETTINGS", "changed from dashboard: " + ", ".join(changed))
        return jsonify(ok=True, changed=changed)

    @app.post("/api/settings/test")
    @auth
    def test_connection():
        """Tests the SAVED settings: login, APs in the selected groups/sites, 5 GHz radio, command."""
        checks = []
        c = col.client
        plat = {"mock": "test data", "classic": "Classic Central", "new": "New Central"}[
            "mock" if cfg.get("mode") == "mock" else cfg.get("platform", "classic")]
        try:
            aps = c.list_aps(col.targets())
            where = c.base if hasattr(c, "base") else "built-in test data"
            checks.append({"ok": True, "name": f"{plat} login", "detail": f"connected to {where}"})
            sel = (cfg.get("targets") or {}).get(target_key(cfg), [])
            scope = f"in {c.target_kind}(s) {', '.join(t['name'] for t in sel)}" if sel else "(all - no group/site selected)"
            up = [a for a in aps if a["status"] == "Up"]
            checks.append({"ok": bool(aps), "name": "Target APs", "detail": f"{len(aps)} APs {scope}, {len(up)} online"})
        except Exception as e:
            checks.append({"ok": False, "name": f"{plat} login", "detail": str(e)[:400]})
            return jsonify(ok=False, checks=checks)
        if up:
            a = up[0]
            try:
                col._radio_cache.pop(a["serial"], None)
                radios = col.target_radios(a)
                checks.append({"ok": True, "name": "5 GHz radio lookup",
                               "detail": f"{a['name']}: watching radio {', '.join(radios)}"})
            except Exception as e:
                checks.append({"ok": False, "name": "5 GHz radio lookup", "detail": str(e)[:300]})
        cmd = cfg["collector"]["attribute"]["command_template"].format(radio=0)
        try:
            r = c.resolve({"command": cmd})
            detail = f"'{cmd}' found in Central's command list (id {r['command_id']})" if "command_id" in r \
                else f"'{cmd}' accepted (New Central runs show commands as text)" if plat == "New Central" \
                else f"'{cmd}' accepted"
            checks.append({"ok": True, "name": "rxf0ovfl command", "detail": detail})
        except Exception as e:
            checks.append({"ok": False, "name": "rxf0ovfl command", "detail": str(e)[:400]})
        return jsonify(ok=all(x["ok"] for x in checks), checks=checks)

    # ---------- target groups / sites ----------
    @app.get("/api/targets")
    @auth
    def targets():
        return jsonify(kind=col.client.target_kind, platform=getattr(col.client, "platform", "classic"),
                       selected=(cfg.get("targets") or {}).get(target_key(cfg), []))

    @app.get("/api/targets/available")
    @auth
    def targets_available():
        try:
            return jsonify(items=col.client.list_targets())
        except Exception as e:
            return jsonify(error=str(e)[:400]), 500

    @app.post("/api/targets")
    @auth
    def save_targets():
        sel = [{"id": str(t["id"]), "name": str(t.get("name") or t["id"])}
               for t in (request.get_json(force=True) or {}).get("selected", [])]
        cfg.setdefault("targets", {})[target_key(cfg)] = sel
        st.save(cfg, config_path)
        db.event(None, "SETTINGS", f"target {col.client.target_kind}s: " + (", ".join(t["name"] for t in sel) or "ALL"))
        jobs.submit(col.poll_cycle)      # refresh the AP list right away
        return jsonify(ok=True, selected=sel)

    # ---------- outputs ----------
    @app.get("/api/runs")
    @auth
    def runs():
        return jsonify(db.q("""SELECT id,serial,ap_name,set_name,trigger,status,ts,finished_ts,
                               length(output) AS size FROM runs ORDER BY id DESC LIMIT 300"""))

    @app.get("/api/runs/<int:run_id>")
    @auth
    def run(run_id):
        return jsonify(db.q("SELECT * FROM runs WHERE id=?", (run_id,), one=True))

    @app.get("/api/runs/<int:run_id>/download")
    @auth
    def download(run_id):
        r = db.q("SELECT * FROM runs WHERE id=?", (run_id,), one=True)
        stamp = time.strftime("%Y%m%d-%H%M", time.localtime(r["ts"]))
        return Response(r["output"] or "", mimetype="text/plain", headers={
            "Content-Disposition": f'attachment; filename="{r["ap_name"]}_{r["set_name"]}_{stamp}.txt"'})

    app.collector = col
    return app


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("-c", "--config", default="config.yaml")
    ap.add_argument("--no-scheduler", action="store_true", help="dashboard only, no automatic polling")
    args = ap.parse_args()
    with open(args.config) as f:
        cfg = yaml.safe_load(f)
    if cfg.get("mode") == "central" and cfg["remediation"].get("dry_run", True):
        logging.warning("dry_run is ON: APs will be flagged and captured but NOT rebooted")
    app = create_app(cfg, args.config)
    if not args.no_scheduler:
        app.collector.start()
    w = cfg.get("web", {})
    try:
        from waitress import serve  # production WSGI server, single process (one scheduler)
        logging.info("serving on %s:%s", w.get("host", "0.0.0.0"), w.get("port", 8080))
        serve(app, host=w.get("host", "0.0.0.0"), port=w.get("port", 8080), threads=8)
    except ImportError:
        app.run(host=w.get("host", "0.0.0.0"), port=w.get("port", 8080), threaded=True)
