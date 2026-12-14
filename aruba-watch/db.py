"""SQLite storage for AP state, samples, command repository and run outputs."""
import json
import sqlite3
import threading
import time

SCHEMA = """
CREATE TABLE IF NOT EXISTS aps (
    serial TEXT PRIMARY KEY,
    name TEXT, site TEXT, group_name TEXT, model TEXT, ip TEXT, status TEXT,
    last_value REAL, prev_value REAL, delta REAL,
    streak INTEGER DEFAULT 0,
    state TEXT DEFAULT 'UNKNOWN',          -- OK | WATCH | TRIGGERED | REBOOTED | OFFLINE | ERROR | UNKNOWN
    last_seen REAL, last_sample_ts REAL,
    last_action_ts REAL, last_reboot_ts REAL,
    post_check_due REAL,
    note TEXT
);
CREATE TABLE IF NOT EXISTS samples (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    serial TEXT, radio TEXT, ts REAL, value REAL
);
CREATE TABLE IF NOT EXISTS radio_state (
    serial TEXT, radio TEXT,
    last_value REAL, prev_value REAL, delta REAL,
    streak INTEGER DEFAULT 0, last_ts REAL,
    PRIMARY KEY(serial, radio)
);
CREATE INDEX IF NOT EXISTS idx_samples_serial_ts ON samples(serial, ts);
CREATE TABLE IF NOT EXISTS command_sets (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT UNIQUE, description TEXT,
    commands TEXT,                          -- JSON list of {command|command_id, arguments?}
    created_ts REAL, updated_ts REAL
);
CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    serial TEXT, ap_name TEXT, set_name TEXT,
    trigger TEXT,                           -- manual | auto-pre-reboot | auto-post-reboot
    status TEXT,                            -- RUNNING | COMPLETED | FAILED
    output TEXT, ts REAL, finished_ts REAL
);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL, serial TEXT, kind TEXT, message TEXT
);
"""


class DB:
    def __init__(self, path):
        self.path = path
        self._lock = threading.Lock()
        with self.conn() as c:
            c.execute("PRAGMA journal_mode=WAL")
            c.executescript(SCHEMA)
            cols = {r[1] for r in c.execute("PRAGMA table_info(aps)")}
            if "post_check_due" not in cols:  # upgrade older databases
                c.execute("ALTER TABLE aps ADD COLUMN post_check_due REAL")

    def conn(self):
        c = sqlite3.connect(self.path, timeout=30)
        c.execute("PRAGMA busy_timeout=30000")
        c.row_factory = sqlite3.Row
        return c

    def q(self, sql, args=(), one=False):
        with self.conn() as c:
            rows = [dict(r) for r in c.execute(sql, args).fetchall()]
        return (rows[0] if rows else None) if one else rows

    def x(self, sql, args=()):
        with self._lock, self.conn() as c:
            cur = c.execute(sql, args)
            return cur.lastrowid

    # ---------- APs ----------
    def upsert_ap(self, ap):
        self.x("""INSERT INTO aps(serial,name,site,group_name,model,ip,status,last_seen)
                  VALUES(?,?,?,?,?,?,?,?)
                  ON CONFLICT(serial) DO UPDATE SET name=excluded.name, site=excluded.site,
                  group_name=excluded.group_name, model=excluded.model, ip=excluded.ip,
                  status=excluded.status, last_seen=excluded.last_seen""",
               (ap["serial"], ap.get("name"), ap.get("site"), ap.get("group_name"),
                ap.get("model"), ap.get("ip"), ap.get("status"), time.time()))

    def get_ap(self, serial):
        return self.q("SELECT * FROM aps WHERE serial=?", (serial,), one=True)

    def update_ap(self, serial, **fields):
        if not fields:
            return
        cols = ",".join(f"{k}=?" for k in fields)
        self.x(f"UPDATE aps SET {cols} WHERE serial=?", (*fields.values(), serial))

    def add_sample(self, serial, radio, value, ts=None):
        self.x("INSERT INTO samples(serial,radio,ts,value) VALUES(?,?,?,?)",
               (serial, str(radio), ts or time.time(), value))

    def history(self, serial, limit=24):
        """{radio: [{ts, value}, ...]} oldest first."""
        out = {}
        for r in self.q("""SELECT radio,ts,value FROM samples WHERE serial=?
                           ORDER BY ts DESC LIMIT ?""", (serial, limit * 4)):
            lst = out.setdefault(r["radio"], [])
            if len(lst) < limit:
                lst.append({"ts": r["ts"], "value": r["value"]})
        return {k: list(reversed(v)) for k, v in sorted(out.items())}

    def radio_states(self, serial=None):
        if serial:
            return self.q("SELECT * FROM radio_state WHERE serial=? ORDER BY radio", (serial,))
        return self.q("SELECT * FROM radio_state ORDER BY serial, radio")

    def get_radio(self, serial, radio):
        return self.q("SELECT * FROM radio_state WHERE serial=? AND radio=?", (serial, str(radio)), one=True)

    def set_radio(self, serial, radio, **f):
        self.x("""INSERT INTO radio_state(serial,radio,last_value,prev_value,delta,streak,last_ts)
                  VALUES(?,?,?,?,?,?,?) ON CONFLICT(serial,radio) DO UPDATE SET
                  last_value=excluded.last_value, prev_value=excluded.prev_value, delta=excluded.delta,
                  streak=excluded.streak, last_ts=excluded.last_ts""",
               (serial, str(radio), f["last_value"], f["prev_value"], f["delta"], f["streak"], time.time()))

    def reset_streaks(self, serial):
        self.x("UPDATE radio_state SET streak=0 WHERE serial=?", (serial,))

    def prune_samples(self, keep_days=30):
        self.x("DELETE FROM samples WHERE ts < ?", (time.time() - keep_days * 86400,))

    # ---------- events ----------
    def event(self, serial, kind, message):
        self.x("INSERT INTO events(ts,serial,kind,message) VALUES(?,?,?,?)", (time.time(), serial, kind, message))

    # ---------- command repository ----------
    def list_sets(self):
        rows = self.q("SELECT * FROM command_sets ORDER BY name")
        for r in rows:
            r["commands"] = json.loads(r["commands"] or "[]")
        return rows

    def get_set(self, id_or_name):
        col = "id" if str(id_or_name).isdigit() else "name"
        r = self.q(f"SELECT * FROM command_sets WHERE {col}=?", (id_or_name,), one=True)
        if r:
            r["commands"] = json.loads(r["commands"] or "[]")
        return r

    def save_set(self, name, description, commands, set_id=None):
        now = time.time()
        if set_id:
            self.x("UPDATE command_sets SET name=?,description=?,commands=?,updated_ts=? WHERE id=?",
                   (name, description, json.dumps(commands), now, set_id))
            return set_id
        return self.x("""INSERT INTO command_sets(name,description,commands,created_ts,updated_ts)
                         VALUES(?,?,?,?,?)""", (name, description, json.dumps(commands), now, now))

    def delete_set(self, set_id):
        self.x("DELETE FROM command_sets WHERE id=?", (set_id,))

    # ---------- runs ----------
    def start_run(self, serial, ap_name, set_name, trigger):
        return self.x("""INSERT INTO runs(serial,ap_name,set_name,trigger,status,output,ts)
                         VALUES(?,?,?,?, 'RUNNING', '', ?)""", (serial, ap_name, set_name, trigger, time.time()))

    def finish_run(self, run_id, status, output):
        self.x("UPDATE runs SET status=?, output=?, finished_ts=? WHERE id=?", (status, output, time.time(), run_id))

    def kv_last_cycle(self):
        r = self.q("SELECT max(ts) AS ts FROM events WHERE kind='CYCLE'", one=True)
        return r["ts"] if r else None
