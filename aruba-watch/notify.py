"""Output archiving (text files in a folder) and reboot e-mail notifications."""
import logging
import os
import re
import smtplib
import ssl
import threading
import time
from email.message import EmailMessage

log = logging.getLogger("notify")


def _safe(s):
    return re.sub(r"[^A-Za-z0-9._-]+", "_", str(s or "unknown")).strip("_") or "unknown"


def _t(ts, fmt="%Y-%m-%d %H:%M:%S %Z"):
    return time.strftime(fmt, time.localtime(ts)) if ts else "-"


class Archiver:
    """Writes every command run to <folder>/<YYYY-MM-DD>/<AP>_<serial>_<set>_<trigger>_<HHMMSS>_run<id>.txt"""

    def __init__(self, cfg, db):
        self.cfg = cfg or {}
        self.db = db
        self.folder = self.cfg.get("folder") or "outputs"
        self.enabled = self.cfg.get("enabled", True)
        if self.enabled:
            os.makedirs(self.folder, exist_ok=True)   # visible right away, even before the first run

    def backfill(self):
        """Write any finished run that has no file yet (e.g. runs from before the folder existed)."""
        if not self.enabled:
            return 0
        have = set()
        for _, _, files in os.walk(self.folder):
            have |= {f.rsplit("_run", 1)[-1][:-4] for f in files if "_run" in f and f.endswith(".txt")}
        n = 0
        for r in self.db.q("SELECT id FROM runs WHERE status != 'RUNNING'"):
            if str(r["id"]) not in have:
                self.write(r["id"])
                n += 1
        return n

    def write(self, run_id):
        if not self.enabled:
            return None
        r = self.db.q("SELECT * FROM runs WHERE id=?", (run_id,), one=True)
        if not r:
            return None
        ap = self.db.get_ap(r["serial"]) or {}
        day = os.path.join(self.folder, _t(r["ts"], "%Y-%m-%d"))
        os.makedirs(day, exist_ok=True)
        name = (f"{_safe(r['ap_name'])}_{_safe(r['serial'])}_{_safe(r['set_name'])}_"
                f"{_safe(r['trigger'])}_{_t(r['ts'], '%H%M%S')}_run{run_id}.txt")
        path = os.path.join(day, name)
        header = (f"# AP:       {r['ap_name']} ({r['serial']})\n"
                  f"# Site:     {ap.get('site', '')}   Group: {ap.get('group_name', '')}   "
                  f"Model: {ap.get('model', '')}   IP: {ap.get('ip', '')}\n"
                  f"# Set:      {r['set_name']}   Trigger: {r['trigger']}   Status: {r['status']}\n"
                  f"# Started:  {_t(r['ts'])}   Finished: {_t(r['finished_ts'])}\n"
                  f"# 5 GHz counter at capture: {ap.get('last_value')} (streak {ap.get('streak')})\n"
                  + "#" * 70 + "\n\n")
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(header + (r["output"] or ""))
        os.replace(tmp, path)
        return path


class Mailer:
    def __init__(self, cfg, db, attr_name="rxf0ovfl"):
        self.cfg = cfg or {}
        self.db = db
        self.attr_name = attr_name
        self.enabled = bool(self.cfg.get("enabled")) and bool(self.cfg.get("to"))

    # ---------- transport ----------
    def _send(self, msg):
        c = self.cfg
        host, port = c["smtp_host"], int(c.get("smtp_port", 587))
        sec = c.get("security", "starttls")  # starttls | ssl | none
        ctx = ssl.create_default_context()
        if sec == "ssl":
            s = smtplib.SMTP_SSL(host, port, context=ctx, timeout=30)
        else:
            s = smtplib.SMTP(host, port, timeout=30)
            if sec == "starttls":
                s.starttls(context=ctx)
        try:
            if c.get("username"):
                s.login(c["username"], c.get("password", ""))
            s.send_message(msg)
        finally:
            s.quit()

    def send(self, subject, body, attachments=(), serial=None, sync=False):
        """attachments: list of (filename, text). Sends in the background; failures go to the event log."""
        if not self.enabled:
            return False
        msg = EmailMessage()
        msg["Subject"] = f"{self.cfg.get('subject_prefix', '[aruba-watch]')} {subject}"
        msg["From"] = self.cfg.get("from") or self.cfg.get("username")
        msg["To"] = ", ".join(self.cfg["to"])
        if self.cfg.get("cc"):
            msg["Cc"] = ", ".join(self.cfg["cc"])
        msg.set_content(body)
        for fname, text in attachments:
            msg.add_attachment((text or "").encode("utf-8"), maintype="text", subtype="plain", filename=fname)

        def go():
            for attempt in range(3):
                try:
                    self._send(msg)
                    self.db.event(serial, "EMAIL", f"sent: {subject}")
                    return True
                except Exception as e:
                    err = e
                    time.sleep(10 * (attempt + 1))
            log.error("e-mail failed: %s", err)
            self.db.event(serial, "ERROR", f"e-mail failed ({subject}): {err}")
            return False
        if sync:
            return go()
        threading.Thread(target=go, daemon=True).start()
        return True

    # ---------- messages ----------
    def _history_text(self, serial):
        lines = []
        for radio, pts in self.db.history(serial, 12).items():
            prev = None
            for p in pts:
                d = "" if prev is None else (f"+{p['value'] - prev:g}" if p["value"] > prev
                                             else ("reset" if p["value"] < prev else "no change"))
                lines.append(f"  {_t(p['ts'], '%Y-%m-%d %H:%M')}  radio {radio}  {p['value']:>12g}  {d}")
                prev = p["value"]
        return "\n".join(lines) or "  (no samples)"

    def reboot_notice(self, serial, reason, capture_run_id=None, files=()):
        ap = self.db.get_ap(serial) or {"name": serial}
        run = self.db.q("SELECT * FROM runs WHERE id=?", (capture_run_id,), one=True) if capture_run_id else None
        body = (f"AP {ap.get('name')} was rebooted.\n\n"
                f"Reason:   {reason}\n"
                f"AP:       {ap.get('name')}  ({serial})\n"
                f"Site:     {ap.get('site', '')}   Group: {ap.get('group_name', '')}\n"
                f"Model:    {ap.get('model', '')}   IP: {ap.get('ip', '')}\n"
                f"Time:     {_t(time.time())}\n\n"
                f"5 GHz {self.attr_name} samples (oldest first):\n{self._history_text(serial)}\n\n")
        if run:
            body += (f"Pre-reboot capture '{run['set_name']}': {run['status']} "
                     f"({len(run['output'] or '')} bytes, attached).\n")
        else:
            body += "No pre-reboot capture was taken.\n"
        if files:
            body += "Saved to:\n" + "\n".join(f"  {f}" for f in files if f) + "\n"
        body += "\nA post-reboot check will be captured and e-mailed separately if configured.\n"
        att = []
        if run:
            att.append((f"{_safe(ap.get('name'))}_{_safe(run['set_name'])}_{_t(run['ts'], '%Y%m%d-%H%M%S')}.txt",
                        run["output"]))
        return self.send(f"AP rebooted: {ap.get('name')} ({ap.get('site', '')})", body, att, serial)

    def post_check_notice(self, serial, run_id, path=None):
        if not self.cfg.get("send_post_check", True):
            return False
        ap = self.db.get_ap(serial) or {"name": serial}
        run = self.db.q("SELECT * FROM runs WHERE id=?", (run_id,), one=True)
        body = (f"Post-reboot check for {ap.get('name')} ({serial}): {run['status']}\n\n"
                f"5 GHz {self.attr_name} samples (oldest first):\n{self._history_text(serial)}\n"
                + (f"\nSaved to: {path}\n" if path else ""))
        att = [(f"{_safe(ap.get('name'))}_{_safe(run['set_name'])}_{_t(run['ts'], '%Y%m%d-%H%M%S')}.txt", run["output"])]
        return self.send(f"Post-reboot check: {ap.get('name')} – {run['status']}", body, att, serial)
