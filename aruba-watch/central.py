"""Aruba Central (Classic Central API gateway) client + a mock client for testing.

Endpoints used (Classic Central / API Gateway):
  POST   /oauth2/token                                   refresh the access token
  GET    /monitoring/v2/aps                              list APs (paged)
  GET    /monitoring/v1/aps/{serial}                     AP details (radios, cpu, mem, ...)
  POST   /device_management/v1/device/{serial}/action/reboot
  GET    /troubleshooting/v1/commands?device_type=IAP    catalog of show commands
  POST   /troubleshooting/v1/devices/{serial}            start a show-command session
  GET    /troubleshooting/v1/devices/{serial}?session_id=N  poll session output
  DELETE /troubleshooting/v1/devices/{serial}?session_id=N  clear the session
"""
import json
import logging
import os
import random
import threading
import time

import requests

log = logging.getLogger("central")


class CentralError(Exception):
    pass


class _Throttle:
    """Simple thread-safe rate limiter (Central allows ~7 calls/s per app)."""

    def __init__(self, per_sec):
        self.min_gap = 1.0 / max(per_sec, 0.1)
        self.lock = threading.Lock()
        self.last = 0.0

    def wait(self):
        with self.lock:
            gap = self.last + self.min_gap - time.time()
            if gap > 0:
                time.sleep(gap)
            self.last = time.time()


def _norm_ap(a):
    return {
        "serial": a.get("serial"),
        "name": a.get("name") or a.get("serial"),
        "site": a.get("site") or "",
        "group_name": a.get("group_name") or "",
        "model": a.get("model") or "",
        "ip": a.get("ip_address") or "",
        "status": a.get("status") or "Unknown",
        "raw": a,
    }


class CentralClient:
    def __init__(self, cfg, token_file="token.json"):
        self.cfg = cfg
        self.base = cfg["base_url"].rstrip("/")
        self.device_type = cfg.get("device_type", "IAP")
        self.token_file = token_file
        self.throttle = _Throttle(cfg.get("rate_limit_per_sec", 6))
        self.s = requests.Session()
        self._tok_lock = threading.Lock()
        self._catalog = None
        self.tokens = {"access_token": cfg.get("access_token"), "refresh_token": cfg.get("refresh_token")}
        # Central rotates refresh tokens, so the latest pair is persisted on disk.
        if os.path.exists(token_file):
            with open(token_file) as f:
                self.tokens.update({k: v for k, v in json.load(f).items() if v})

    # ---------------- auth / transport ----------------
    def refresh(self):
        with self._tok_lock:
            r = self.s.post(f"{self.base}/oauth2/token", params={
                "client_id": self.cfg["client_id"],
                "client_secret": self.cfg["client_secret"],
                "grant_type": "refresh_token",
                "refresh_token": self.tokens["refresh_token"],
            }, timeout=30)
            if r.status_code != 200:
                raise CentralError(f"token refresh failed: {r.status_code} {r.text[:300]}")
            data = r.json()
            self.tokens = {"access_token": data["access_token"], "refresh_token": data["refresh_token"]}
            with open(self.token_file, "w") as f:
                json.dump(self.tokens, f)
            os.chmod(self.token_file, 0o600)
            log.info("Central access token refreshed")

    def req(self, method, path, retry=True, **kw):
        for attempt in range(4):
            self.throttle.wait()
            headers = {"Authorization": f"Bearer {self.tokens['access_token']}", "Accept": "application/json"}
            r = self.s.request(method, f"{self.base}{path}", headers=headers, timeout=60, **kw)
            if r.status_code == 401 and retry:
                self.refresh()
                retry = False
                continue
            if r.status_code == 429 or r.status_code >= 500:
                time.sleep(2 ** attempt)
                continue
            if r.status_code >= 400:
                raise CentralError(f"{method} {path} -> {r.status_code} {r.text[:300]}")
            return r.json() if r.content else {}
        raise CentralError(f"{method} {path} failed after retries ({r.status_code})")

    def get(self, path, **params):
        return self.req("GET", path, params=params or None)

    # ---------------- inventory / monitoring ----------------
    platform = "classic"
    target_kind = "group"

    def list_targets(self):
        """All configuration groups in the tenant (Classic Central targets APs by group)."""
        out, offset = [], 0
        while True:
            data = self.get("/configuration/v2/groups", limit=100, offset=offset)
            rows = data.get("data", [])
            for r in rows:
                name = r[0] if isinstance(r, list) else r
                out.append({"id": name, "name": name})
            offset += len(rows)
            if not rows or offset >= data.get("total", 0):
                break
        return out

    def _aps_page_loop(self, params):
        out, offset = [], 0
        while True:
            data = self.get("/monitoring/v2/aps", limit=1000, offset=offset, **params)
            aps = data.get("aps", [])
            out += [_norm_ap(a) for a in aps]
            offset += len(aps)
            if not aps or offset >= data.get("total", data.get("count", 0)) or len(aps) < 1000:
                break
        return out

    def list_aps(self, targets=None):
        """targets = list of group names; empty = every AP (optionally narrowed by filters)."""
        if targets:
            out = []
            for g in targets:
                out += self._aps_page_loop({"group": g})
            return out
        f = self.cfg.get("filters") or {}
        params = {k: v for k, v in {"group": f.get("group"), "site": f.get("site"),
                                    "label": f.get("label")}.items() if v}
        return self._aps_page_loop(params)

    def radio_bands(self, serial):
        """[(radio_index, band_text)] from the AP detail call."""
        det = self.ap_detail(serial) or {}
        return [(str(r.get("index", i)), f"{r.get('radio_name', '')} {r.get('radio_type', '')} {r.get('band', '')}")
                for i, r in enumerate(det.get("radios") or [])]

    def ap_detail(self, serial):
        return self.get(f"/monitoring/v1/aps/{serial}")

    def reboot(self, serial):
        return self.req("POST", f"/device_management/v1/device/{serial}/action/reboot")

    # ---------------- troubleshooting (show commands) ----------------
    def command_catalog(self):
        if self._catalog is None:
            data = self.get("/troubleshooting/v1/commands", device_type=self.device_type)
            found = []

            def walk(o):
                if isinstance(o, dict):
                    if "command_id" in o and ("command" in o or "name" in o):
                        found.append({"command_id": o["command_id"],
                                      "command": o.get("command") or o.get("name"),
                                      "arguments": o.get("arguments") or []})
                    for v in o.values():
                        walk(v)
                elif isinstance(o, list):
                    for v in o:
                        walk(v)
            walk(data)
            self._catalog = found
        return self._catalog

    def resolve(self, item):
        """Turn {'command': 'show version'} into {'command_id': N}."""
        if item.get("command_id") is not None:
            return {"command_id": int(item["command_id"]), "arguments": item.get("arguments", [])}
        text = " ".join(item["command"].split()).lower()
        cat = self.command_catalog()
        for c in cat:
            if " ".join((c["command"] or "").split()).lower() == text:
                return {"command_id": c["command_id"], "arguments": item.get("arguments", [])}
        # "show ap debug radio-stats 0" -> catalog "show ap debug radio-stats" + argument "0"
        best = None
        for c in cat:
            base = " ".join((c["command"] or "").split()).lower()
            if base and text.startswith(base + " ") and c.get("arguments") and (not best or len(base) > len(best[1])):
                best = (c, base)
        if best:
            c, base = best
            extra = item["command"].split()[len(base.split()):]
            names = [a.get("name") if isinstance(a, dict) else str(a) for a in c["arguments"]]
            args = [{"name": n, "value": v} for n, v in zip(names, extra)]
            return {"command_id": c["command_id"], "arguments": args}
        raise CentralError(f"command not in Central catalog for {self.device_type}: {item['command']!r}")

    def run_commands(self, serial, items, timeout=300):
        cmds = []
        for it in items:
            c = self.resolve(it)
            if not c["arguments"]:
                c.pop("arguments")
            cmds.append(c)
        body = {"device_type": self.device_type, "commands": cmds}
        start = self.req("POST", f"/troubleshooting/v1/devices/{serial}", json=body)
        sid = start.get("session_id")
        if sid is None:
            raise CentralError(f"no session_id returned: {start}")
        deadline = time.time() + timeout
        try:
            while time.time() < deadline:
                time.sleep(5)
                res = self.get(f"/troubleshooting/v1/devices/{serial}", session_id=sid)
                if str(res.get("status", "")).upper() == "COMPLETED":
                    return res.get("output", "")
                if str(res.get("status", "")).upper() in ("FAILED", "EXPIRED"):
                    raise CentralError(f"session {sid} {res.get('status')}: {res.get('message')}")
            raise CentralError(f"session {sid} timed out after {timeout}s")
        finally:
            try:
                self.req("DELETE", f"/troubleshooting/v1/devices/{serial}", params={"session_id": sid})
            except Exception:
                pass


class NewCentralClient:
    """HPE Aruba Networking Central ("New Central", on HPE GreenLake).

    Auth: GreenLake personal API client (client ID + secret), client-credentials grant.
    There is no refresh token: a fresh access token is requested whenever needed.
      POST {token_url}                                               access token
      GET  /network-monitoring/v1/sites-health                       sites (targets)
      GET  /network-monitoring/v1/aps?filter=siteId eq '<id>'        APs per site (cursor paging)
      GET  /network-monitoring/v1/aps/{serial}/radios                radios + band
      POST /network-troubleshooting/v1/aps/{serial}/showCommands     {"commands": [...]}  (max 20)
      GET  /network-troubleshooting/v1/aps/{serial}/showCommands/async-operations/{task-id}
      POST /network-troubleshooting/v1/aps/{serial}/reboot
    """
    platform = "new"
    target_kind = "site"
    device_type = "aps"

    def __init__(self, cfg):
        self.cfg = cfg
        self.base = cfg["base_url"].rstrip("/")
        self.token_url = cfg.get("token_url") or "https://sso.common.cloud.hpe.com/as/token.oauth2"
        self.throttle = _Throttle(cfg.get("rate_limit_per_sec", 5))
        self.s = requests.Session()
        self._tok_lock = threading.Lock()
        self._token, self._exp = None, 0

    def refresh(self):
        with self._tok_lock:
            r = self.s.post(self.token_url, data={
                "grant_type": "client_credentials",
                "client_id": self.cfg["client_id"],
                "client_secret": self.cfg["client_secret"]}, timeout=30)
            if r.status_code != 200:
                raise CentralError(f"GreenLake token request failed: {r.status_code} {r.text[:300]}")
            d = r.json()
            self._token = d["access_token"]
            self._exp = time.time() + int(d.get("expires_in", 7200)) - 300
            log.info("New Central access token obtained")

    def req(self, method, path, retry=True, **kw):
        if not self._token or time.time() > self._exp:
            self.refresh()
        for attempt in range(4):
            self.throttle.wait()
            r = self.s.request(method, f"{self.base}{path}", timeout=60,
                               headers={"Authorization": f"Bearer {self._token}", "Accept": "application/json"}, **kw)
            if r.status_code == 401 and retry:
                self.refresh()
                retry = False
                continue
            if r.status_code == 429 or r.status_code >= 500:
                time.sleep(2 ** attempt)
                continue
            if r.status_code >= 400:
                raise CentralError(f"{method} {path} -> {r.status_code} {r.text[:300]}")
            if not r.content:
                return {}
            try:
                return r.json()
            except ValueError:
                return {"text": r.text}
        raise CentralError(f"{method} {path} failed after retries ({r.status_code})")

    def get(self, path, **params):
        return self.req("GET", path, params={k: v for k, v in params.items() if v is not None} or None)

    # ---------- targets / inventory ----------
    def list_targets(self):
        out, offset = [], 0
        while True:
            d = self.get("/network-monitoring/v1/sites-health", limit=100, offset=offset)
            items = d.get("items", [])
            for it in items:
                sid = it.get("id") or it.get("siteId") or it.get("site-id")
                out.append({"id": str(sid), "name": it.get("name") or it.get("siteName") or str(sid)})
            offset += len(items)
            if not items or offset >= d.get("total", 0):
                break
        return out

    @staticmethod
    def _norm(a):
        st = str(a.get("status", "")).upper()
        return {
            "serial": a.get("serialNumber") or a.get("serial"),
            "name": a.get("deviceName") or a.get("name") or a.get("serialNumber"),
            "site": a.get("siteName") or a.get("site") or "",
            "site_id": str(a.get("siteId") or ""),
            "group_name": a.get("deviceGroupName") or a.get("clusterName") or "",
            "model": a.get("model") or "",
            "ip": a.get("ipv4") or a.get("ipAddress") or "",
            "status": "Up" if st in ("ONLINE", "UP") else ("Down" if st else "Unknown"),
            "raw": a,
        }

    def _aps(self, flt=None):
        out, nxt = [], 1
        while True:
            d = self.get("/network-monitoring/v1/aps", filter=flt, limit=1000, next=nxt)
            items = d.get("items", [])
            out += [self._norm(a) for a in items]
            if not items or len(out) >= d.get("total", 0) or d.get("next") in (None, ""):
                break
            nxt = int(d["next"])
        return out

    def list_aps(self, targets=None):
        """targets = list of site IDs; empty = every AP in the workspace."""
        if not targets:
            return self._aps()
        out = []
        for sid in targets:
            out += self._aps(f"siteId eq '{sid}'")
        return out

    def ap_detail(self, serial):
        return self.get(f"/network-monitoring/v1/aps/{serial}")

    def radio_bands(self, serial):
        d = self.get(f"/network-monitoring/v1/aps/{serial}/radios")
        items = d.get("items", d.get("radios", d if isinstance(d, list) else []))
        out = []
        for i, r in enumerate(items):
            idx = next((r[k] for k in ("radioNumber", "radioIndex", "index", "radio", "radioId") if k in r), i)
            # real tenant: {"radioNumber": 0, "band": "5 GHz", "bandwidth": "80 MHz", ...}
            band = str(r.get("band") or r.get("radioBand") or r.get("frequencyBand") or "")
            out.append((str(idx), band))
        return out

    # ---------- actions ----------
    def reboot(self, serial):
        return self.req("POST", f"/network-troubleshooting/v1/aps/{serial}/reboot")

    def command_catalog(self):
        return []   # New Central takes free-text show commands; no ID catalog needed

    def resolve(self, item):
        cmd = (item.get("command") or "").strip()
        if not cmd.lower().startswith("show "):
            raise CentralError(f"New Central only runs commands starting with 'show ': {cmd!r}")
        return {"command": cmd}

    @staticmethod
    def _text(res):
        """Flatten the async-operation result into plain text."""
        if isinstance(res.get("output"), str):
            return res["output"]
        parts = []

        def walk(o, label=None):
            if isinstance(o, dict):
                cmd = o.get("command") or o.get("commandName") or label
                txt = next((o[k] for k in ("output", "rawOutput", "commandOutput", "result", "response")
                            if isinstance(o.get(k), str)), None)
                if txt is not None:
                    parts.append(f"=== {cmd or 'output'} ===\n{txt}\n")
                    return
                for k, v in o.items():
                    if k not in ("status", "taskId", "id"):
                        walk(v, cmd)
            elif isinstance(o, list):
                for v in o:
                    walk(v, label)
        walk(res)
        return "\n".join(parts) if parts else json.dumps(res, indent=2)

    def run_commands(self, serial, items, timeout=300):
        cmds = [self.resolve(i)["command"] for i in items]
        out = []
        for k in range(0, len(cmds), 20):       # API limit: 20 commands per request
            start = self.req("POST", f"/network-troubleshooting/v1/aps/{serial}/showCommands",
                             json={"commands": cmds[k:k + 20]})
            task = str(start.get("location", "")).rstrip("/").split("/")[-1] or start.get("taskId") or start.get("id")
            if not task:
                raise CentralError(f"no task id in response: {start}")
            deadline = time.time() + timeout
            while True:
                time.sleep(5)
                res = self.get(f"/network-troubleshooting/v1/aps/{serial}/showCommands/async-operations/{task}")
                st = str(res.get("status", "")).upper()
                if st == "COMPLETED":
                    out.append(self._text(res))
                    break
                if st == "FAILED":
                    raise CentralError(f"show command task {task} failed: {json.dumps(res)[:300]}")
                if time.time() > deadline:
                    raise CentralError(f"show command task {task} timed out after {timeout}s")
        return "\n".join(out)


class MockCentral:
    """Fake tenant: some APs have a counter that keeps climbing, so you can see the whole flow."""

    def __init__(self, cfg, n=36):
        rnd = random.Random(7)
        self.device_type = "IAP"
        sites = ["HQ-Floor1", "HQ-Floor2", "Warehouse", "Branch-SJC"]
        self.aps = {}
        for i in range(n):
            serial = f"CNK{rnd.randint(1000000, 9999999)}"
            self.aps[serial] = {
                "serial": serial, "name": f"AP-{sites[i % 4].split('-')[0][:3].upper()}-{i + 1:02d}",
                "site": sites[i % 4], "group_name": "Corp-Wireless", "model": rnd.choice(["535", "635", "555"]),
                "ip_address": f"10.20.{i // 50}.{i % 50 + 10}",
                "status": "Down" if i in (5, 29) else "Up",
                # rxf0ovfl on the 5 GHz radio: leaky APs climb ~50/sample, healthy APs keep
                # an old non-zero value that never moves (must NOT alert).
                "_counter": rnd.choice([0, 0, 50, 120, 300]), "_counter24": rnd.randint(0, 900),
                "_leaky": i % 6 == 0 or i in (13, 22), "_blip": i in (8, 17),
                "_radio5": "1" if i == 9 else "0",
            }
        self.catalog = [{"command_id": 100 + k, "command": c, "arguments": []} for k, c in enumerate([
            "show version", "show ap debug system-status", "show log system", "show clients",
            "show ap debug counters", "show tech-support", "show aps", "show ap bss-table",
            "show ap debug radio-stats", "show ap debug radio-info"])]
        self.catalog[-1]["arguments"] = [{"name": "radio"}]
        self.catalog[-2]["arguments"] = [{"name": "radio"}]

    platform = "mock"
    target_kind = "site"

    def list_targets(self):
        return [{"id": s, "name": s} for s in sorted({a["site"] for a in self.aps.values()})]

    def radio_bands(self, serial):
        return [(str(r["index"]), r["radio_name"]) for r in self.ap_detail(serial)["radios"]]

    def _tick(self, a):
        a["_counter24"] += random.randint(0, 40)   # 2.4 GHz noise, should be ignored
        if a["_leaky"]:
            a["_counter"] += 50
        elif a["_blip"] and random.random() < 0.5:
            a["_counter"] += 3                        # occasional single bump -> WATCH, not reboot

    def list_aps(self, targets=None):
        for a in self.aps.values():
            self._tick(a)
        return [_norm_ap(a) for a in self.aps.values() if not targets or a["site"] in targets]

    def ap_detail(self, serial):
        a = self.aps[serial]
        r5, r24 = a["_radio5"], "1" if a["_radio5"] == "0" else "0"
        return {"serial": serial, "radios": sorted([
            {"index": int(r5), "radio_name": "Radio 5 GHz", "rxf0ovfl": a["_counter"]},
            {"index": int(r24), "radio_name": "Radio 2.4 GHz", "rxf0ovfl": a["_counter24"]}],
            key=lambda r: r["index"])}

    def get(self, path, **params):
        return {}

    def reboot(self, serial):
        self.aps[serial]["_counter"] = 0
        self.aps[serial]["_leaky"] = random.random() < 0.3
        return {"state": "Success", "description": "Reboot initiated (mock)"}

    def command_catalog(self):
        return self.catalog

    def run_commands(self, serial, items, timeout=300):
        time.sleep(1)
        a = self.aps[serial]
        out = []
        for it in items:
            cmd = it.get("command") or f"command_id {it.get('command_id')}"
            if cmd.startswith("show ap debug radio-info"):
                r = cmd.split()[-1]
                val = a["_counter"] if r == a["_radio5"] else a["_counter24"]
                out.append(f"=== {cmd} ===\nCOMMAND={cmd}\nwl -i wifi{r} counters\n"
                           f"rxbadfcs {random.randint(0, 9999)} rxfrmtoolong 12 rxfrmtooshrt 160 rxanyerr 0\n"
                           f"rxf0ovfl {val} rxf1ovfl 2 rxhlovfl 0 pmqovfl 0\n"
                           f"rxctlucast {random.randint(0, 99999)} rxrtsucast 1829885\n")
                continue
            out.append(f"=== {cmd} ===\n{a['name']} ({serial}) model {a['model']}\n"
                       f"Counter value: {a['_counter']}\nUptime: {random.randint(1, 900)}h\n(mock output)\n")
        return "\n".join(out)
