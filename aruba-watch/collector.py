"""Polling, increase detection and remediation (capture -> reboot -> post-check)."""
import logging
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor

log = logging.getLogger("collector")


# ---------------- attribute extraction ----------------
def resolve_path(obj, path):
    """'radios[*].tx_drops' -> list of values; 'cpu_utilization' -> [value]."""
    cur = [obj]
    for part in re.findall(r"[^.\[\]]+|\[\*\]|\[\d+\]", path):
        nxt = []
        for o in cur:
            if part == "[*]":
                nxt += o if isinstance(o, list) else []
            elif part.startswith("["):
                i = int(part[1:-1])
                if isinstance(o, list) and len(o) > i:
                    nxt.append(o[i])
            elif isinstance(o, dict) and part in o:
                nxt.append(o[part])
        cur = nxt
    return cur


def aggregate(values, how="sum"):
    nums = []
    for v in values:
        try:
            nums.append(float(v))
        except (TypeError, ValueError):
            pass
    if not nums:
        return None
    return {"sum": sum, "max": max, "min": min, "first": lambda x: x[0]}[how](nums)


class Collector:
    def __init__(self, cfg, db, client):
        self.cfg = cfg
        self.db = db
        self.client = client
        self.ccfg = cfg["collector"]
        self.rcfg = cfg["remediation"]
        self.attr = self.ccfg["attribute"]
        self.cycle_lock = threading.Lock()
        self.pool = ThreadPoolExecutor(max_workers=self.ccfg.get("workers", 5))
        self.last_cycle = None
        self.next_cycle = None
        self._radio_cache = {}
        from notify import Archiver, Mailer
        self.archiver = Archiver(cfg.get("outputs"), db)
        self.mailer = Mailer(cfg.get("email"), db, self.attr.get("name", "counter"))
        self.run_paths = {}

    # ---------- which APs to watch ----------
    def targets(self):
        """Classic: list of group names. New Central: list of site IDs. Empty = all APs."""
        t = self.cfg.get("targets") or {}
        if self.cfg.get("mode") == "mock":
            return [x["id"] for x in t.get("mock_sites", [])]
        if (self.cfg.get("platform") or "classic") == "new":
            return [x["id"] for x in t.get("new_central_sites", [])]
        return [x["id"] for x in t.get("classic_groups", [])]

    # ---------- which radios to watch ----------
    def target_radios(self, ap):
        """Radio ids to watch on this AP (5 GHz only by default).

        With attribute.band set (e.g. "5"), the AP's radio list from Central
        (/monitoring/v1/aps/{serial}) is used to find the radio(s) on that band,
        so models that number radios differently are still handled. Falls back
        to attribute.radios (default ["0"], the 5 GHz radio on most Aruba APs).
        """
        serial = ap["serial"]
        if serial in self._radio_cache:
            return self._radio_cache[serial]
        radios = [str(r) for r in self.attr.get("radios", ["0"])]
        band = self.attr.get("band")
        if band:
            try:
                pat = re.compile(rf"(?<![\d.]){re.escape(str(band))}(\s*ghz|g\b)", re.I)
                found = [idx for idx, txt in self.client.radio_bands(serial)
                         if pat.search(str(txt).replace("_", " "))]
                if found:
                    radios = found
            except Exception as e:
                log.warning("band lookup failed for %s: %s (using %s)", serial, e, radios)
        self._radio_cache[serial] = radios
        return radios

    # ---------- reading the counter (per radio) ----------
    def read_values(self, ap):
        """Return {radio_id: counter_value} for the watched radio(s) of one AP."""
        src = self.attr.get("source", "command")
        serial = ap["serial"]
        radios = self.target_radios(ap)
        if src == "command":
            tmpl = self.attr["command_template"]            # e.g. "show ap debug radio-stats {radio}"
            cmds = [tmpl.format(radio=r) for r in radios]
            out = self.client.run_commands(serial, [{"command": c} for c in cmds])
            rr = self.attr.get("radio_regex")
            if rr:  # optional regex with named groups (?P<radio>..) and (?P<value>..)
                vals = {m.group("radio"): float(m.group("value")) for m in re.finditer(rr, out, re.M)}
                return {r: v for r, v in vals.items() if r in radios}
            # one command per radio, in order -> first counter match of each block
            found = re.findall(self.attr["regex"], out, re.M)
            if len(found) != len(radios):
                raise ValueError(f"expected {len(radios)} {self.attr.get('name')} value(s), found {len(found)}")
            return {r: float(v) for r, v in zip(radios, found)}
        if src == "detail":
            data = self.client.ap_detail(serial)
        elif src == "endpoint":
            data = self.client.get(self.attr["endpoint"].format(serial=serial))
        elif src == "list":
            data = ap["raw"]
        else:
            raise ValueError(f"unknown attribute source {src}")
        vals = resolve_path(data, self.attr["path"])
        return {str(i): float(v) for i, v in enumerate(vals) if v is not None and str(i) in radios}

    # ---------- one polling cycle ----------
    def poll_cycle(self):
        if not self.cycle_lock.acquire(blocking=False):
            log.info("cycle already running, skipping")
            return
        try:
            t0 = time.time()
            aps = self.client.list_aps(self.targets())
            excl = set(self.rcfg.get("exclude_serials") or [])
            for ap in aps:
                self.db.upsert_ap(ap)
            seen = {a["serial"] for a in aps}
            for row in self.db.q("SELECT serial FROM aps WHERE state != 'UNTARGETED'"):
                if row["serial"] not in seen:   # not in the selected groups/sites any more
                    self.db.update_ap(row["serial"], state="UNTARGETED")
            up = [a for a in aps if str(a["status"]).lower() == "up"]
            for a in aps:
                if a not in up:
                    self.db.update_ap(a["serial"], state="OFFLINE")

            def sample(ap):
                try:
                    return ap, self.read_values(ap), None
                except Exception as e:
                    return ap, None, e

            triggered = []
            for ap, values, err in self.pool.map(sample, up):
                if err or not values:
                    self.db.update_ap(ap["serial"], state="ERROR",
                                      note=str(err or f"{self.attr.get('name')} not found in output")[:300])
                    continue
                if self.evaluate(ap, values) and ap["serial"] not in excl:
                    triggered.append(ap)

            # cooldown applies to any action (also dry-run captures), so an AP is handled once per window
            cool = self.rcfg.get("cooldown_hours", 6) * 3600
            triggered = [a for a in triggered
                         if time.time() - ((self.db.get_ap(a["serial"]) or {}).get("last_action_ts") or 0) > cool]
            limit = self.rcfg.get("max_reboots_per_cycle", 5)
            for ap in triggered[:limit]:
                self.pool.submit(self.remediate, ap["serial"])
            for ap in triggered[limit:]:
                self.db.event(ap["serial"], "SKIPPED", f"over max_reboots_per_cycle ({limit}); retry next cycle")
            self.db.prune_samples(self.ccfg.get("keep_days", 30))
            self.last_cycle = time.time()
            self.db.event(None, "CYCLE", f"polled {len(aps)} APs ({len(up)} up), "
                                         f"{len(triggered)} triggered, {time.time() - t0:.1f}s")
        except Exception as e:
            log.exception("poll cycle failed")
            self.db.event(None, "ERROR", f"poll cycle failed: {e}")
        finally:
            self.cycle_lock.release()

    def evaluate(self, ap, values):
        """Compare every radio with its previous sample.

        Only a *rising* counter counts: 50 -> 100 -> 150 -> 200 builds a streak,
        50 -> 50 -> 50 (old non-zero value that never moves) stays OK, and a drop
        (counter cleared / AP rebooted) resets the streak.
        Returns True when remediation should fire.
        """
        serial, name = ap["serial"], ap["name"]
        label = self.attr.get("name", "counter")
        min_delta = self.ccfg.get("min_delta", 1)
        need = self.ccfg.get("consecutive_increases", 3)
        worst = None
        for radio, value in values.items():
            r = self.db.get_radio(serial, radio) or {}
            prev, streak = r.get("last_value"), r.get("streak") or 0
            delta = None if prev is None else value - prev
            streak = streak + 1 if (delta is not None and delta >= min_delta) else 0
            self.db.set_radio(serial, radio, last_value=value, prev_value=prev, delta=delta, streak=streak)
            self.db.add_sample(serial, radio, value)
            if worst is None or (streak, delta or 0) > (worst[1], worst[2] or 0):
                worst = (radio, streak, delta, value, prev)

        radio, streak, delta, value, prev = worst
        row = self.db.get_ap(serial) or {}
        cooldown = self.rcfg.get("cooldown_hours", 6) * 3600
        in_cooldown = row.get("last_reboot_ts") and time.time() - row["last_reboot_ts"] < cooldown
        if in_cooldown:
            state = "REBOOTED"
        elif streak >= need:
            state = "TRIGGERED"
        elif streak > 0:
            state = "WATCH"
        else:
            state = "OK"
        self.db.update_ap(serial, prev_value=prev, last_value=value, delta=delta, streak=streak,
                          state=state, last_sample_ts=time.time(),
                          note=f"radio {radio}" if streak else None)
        if state == "TRIGGERED":
            self.db.event(serial, "INCREASE", f"{name} radio {radio}: {label} {prev:g} -> {value:g} "
                                              f"(+{delta:g}), rising {streak} samples in a row")
            return self.rcfg.get("enabled", True)
        if state == "WATCH":
            self.db.event(serial, "WATCH", f"{name} radio {radio}: {label} +{delta:g} ({streak}/{need})")
        return False

    # ---------- remediation ----------
    def run_set(self, serial, set_name, trigger="manual"):
        cs = self.db.get_set(set_name)
        ap = self.db.get_ap(serial) or {"name": serial}
        run_id = self.db.start_run(serial, ap.get("name"), set_name, trigger)
        ok = False
        if not cs:
            self.db.finish_run(run_id, "FAILED", f"command set {set_name!r} not found")
        else:
            try:
                out = self.client.run_commands(serial, cs["commands"])
                self.db.finish_run(run_id, "COMPLETED", out)
                ok = True
            except Exception as e:
                self.db.finish_run(run_id, "FAILED", f"{type(e).__name__}: {e}")
        try:
            self.run_paths[run_id] = self.archiver.write(run_id)   # every output also lands in the folder
        except Exception as e:
            self.db.event(serial, "ERROR", f"could not save run #{run_id} to folder: {e}")
        return run_id, ok

    def remediate(self, serial):
        ap = self.db.get_ap(serial)
        name = ap["name"] if ap else serial
        dry = self.rcfg.get("dry_run", True)
        run_id = None
        try:
            cap = self.rcfg.get("capture_set")
            if cap:
                run_id, ok = self.run_set(serial, cap, "auto-pre-reboot")
                self.db.event(serial, "CAPTURE", f"{name}: '{cap}' {'ok' if ok else 'FAILED'} (run #{run_id})")
                if not ok and self.rcfg.get("require_capture_before_reboot", True):
                    self.db.event(serial, "ERROR", f"{name}: capture failed, reboot skipped")
                    return
            ap = self.db.get_ap(serial) or ap
            reason = (f"5 GHz {self.attr.get('name')} rose {(ap or {}).get('streak')} samples in a row "
                      f"(now {(ap or {}).get('last_value'):g})") if ap and ap.get("last_value") is not None \
                else f"{self.attr.get('name')} rising"
            if dry:
                self.db.event(serial, "DRY_RUN", f"{name}: would reboot now (dry_run=true)")
                self.db.update_ap(serial, last_action_ts=time.time(), note="dry-run: reboot not sent")
                if self.mailer.cfg.get("notify_on_dry_run"):
                    self.mailer.reboot_notice(serial, "[DRY RUN - NOT rebooted] " + reason, run_id,
                                              [self.run_paths.get(run_id)])
                return
            self.client.reboot(serial)
            now = time.time()
            self.db.update_ap(serial, state="REBOOTED", streak=0, last_action_ts=now, last_reboot_ts=now)
            self.db.reset_streaks(serial)
            self.db.event(serial, "REBOOT", f"{name}: reboot sent")
            self.mailer.reboot_notice(serial, reason, run_id, [self.run_paths.get(run_id)])
            if self.rcfg.get("post_reboot_set"):
                # stored in the DB so the post-reboot check still happens if the service restarts
                delay = self.rcfg.get("post_reboot_delay_minutes", 15) * 60
                self.db.update_ap(serial, post_check_due=now + delay)
        except Exception as e:
            log.exception("remediation failed")
            self.db.event(serial, "ERROR", f"{name}: remediation failed: {e}")

    def manual_reboot(self, serial):
        if self.rcfg.get("dry_run", True):
            self.db.event(serial, "DRY_RUN", "manual reboot requested (dry_run=true, not sent)")
            return False
        self.client.reboot(serial)
        now = time.time()
        self.db.update_ap(serial, state="REBOOTED", streak=0, last_action_ts=now, last_reboot_ts=now)
        self.db.reset_streaks(serial)
        self.db.event(serial, "REBOOT", "manual reboot sent from dashboard")
        self.mailer.reboot_notice(serial, "manual reboot from the dashboard")
        return True

    # ---------- 24x7 scheduler ----------
    def run_due_post_checks(self):
        post = self.rcfg.get("post_reboot_set")
        for ap in self.db.q("SELECT serial,name FROM aps WHERE post_check_due IS NOT NULL AND post_check_due <= ?",
                            (time.time(),)):
            self.db.update_ap(ap["serial"], post_check_due=None)
            if post:
                run_id, ok = self.run_set(ap["serial"], post, "auto-post-reboot")
                self.db.event(ap["serial"], "POST_CHECK", f"{ap['name']}: '{post}' {'ok' if ok else 'FAILED'} (run #{run_id})")
                self.mailer.post_check_notice(ap["serial"], run_id, self.run_paths.get(run_id))

    def start(self):
        """Poll every interval_minutes, aligned to the last cycle stored in the DB,
        so a restart neither skips a cycle nor double-polls."""
        interval = self.ccfg.get("interval_minutes", 120) * 60
        self.last_cycle = self.db.kv_last_cycle()
        self.next_cycle = (self.last_cycle + interval) if self.last_cycle else time.time()
        self.next_cycle = max(self.next_cycle, time.time() + 5)

        def loop():
            while True:
                try:
                    if time.time() >= self.next_cycle:
                        # read every time so an interval changed in Settings takes effect
                        self.next_cycle = time.time() + self.ccfg.get("interval_minutes", 120) * 60
                        self.poll_cycle()
                    self.run_due_post_checks()
                    self.heartbeat = time.time()
                except Exception:
                    log.exception("scheduler loop error (continuing)")
                time.sleep(20)
        self.heartbeat = time.time()
        threading.Thread(target=loop, daemon=True, name="scheduler").start()

    def health(self):
        """Healthy if the scheduler thread is alive and cycles are not overdue."""
        interval = self.ccfg.get("interval_minutes", 120) * 60
        now = time.time()
        problems = []
        if now - getattr(self, "heartbeat", 0) > 300:
            problems.append("scheduler thread stalled")
        if self.last_cycle and now - self.last_cycle > 2 * interval + 600:
            problems.append("no completed poll cycle in over 2 intervals")
        return (not problems), problems
