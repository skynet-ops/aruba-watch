"""Settings editable from the dashboard: schema, masking of secrets, save to config.yaml, live apply."""
import os
import shutil
import time

import yaml

# path -> type. Only these keys can be changed from the GUI.
FIELDS = {
    "mode": "str",
    "platform": "str",
    "new_central.base_url": "str",
    "new_central.client_id": "str",
    "new_central.client_secret": "secret",
    "new_central.token_url": "str",
    "central.base_url": "str",
    "central.client_id": "str",
    "central.client_secret": "secret",
    "central.access_token": "secret",
    "central.refresh_token": "secret",
    "central.device_type": "str",
    "collector.interval_minutes": "int",
    "collector.attribute.command_template": "str",
    "collector.attribute.regex": "str",
    "collector.attribute.band": "str",
    "collector.consecutive_increases": "int",
    "collector.min_delta": "float",
    "remediation.enabled": "bool",
    "remediation.dry_run": "bool",
    "remediation.capture_set": "str",
    "remediation.post_reboot_set": "str",
    "remediation.post_reboot_delay_minutes": "int",
    "remediation.cooldown_hours": "float",
    "remediation.max_reboots_per_cycle": "int",
    "remediation.exclude_serials": "list",
    "outputs.folder": "str",
    "email.enabled": "bool",
    "email.smtp_host": "str",
    "email.smtp_port": "int",
    "email.security": "str",
    "email.username": "str",
    "email.password": "secret",
    "email.from": "str",
    "email.to": "list",
    "email.send_post_check": "bool",
    "email.notify_on_dry_run": "bool",
}
# shown when a key is missing from config.yaml (e.g. an older file)
DEFAULTS = {"platform": "classic", "new_central.token_url": "https://sso.common.cloud.hpe.com/as/token.oauth2",
            "email.smtp_port": 587, "email.security": "starttls", "email.send_post_check": True,
            "outputs.folder": "outputs", "central.device_type": "IAP", "collector.attribute.band": "5",
            "remediation.post_reboot_delay_minutes": 15, "remediation.cooldown_hours": 6,
            "remediation.max_reboots_per_cycle": 5, "collector.min_delta": 1}
TOKEN_FIELDS = ("central.access_token", "central.refresh_token")


def get_path(cfg, path, default=None):
    cur = cfg
    for p in path.split("."):
        if not isinstance(cur, dict) or p not in cur:
            return default
        cur = cur[p]
    return cur


def set_path(cfg, path, value):
    parts = path.split(".")
    cur = cfg
    for p in parts[:-1]:
        if not isinstance(cur.get(p), dict):
            cur[p] = {}
        cur = cur[p]
    cur[parts[-1]] = value


def _hint(v):
    v = str(v or "")
    if not v or v.isupper() or v.startswith("YOUR_") or v.startswith("INITIAL_"):
        return ""            # placeholder from the example file = not set
    return "…" + v[-4:]


def public_view(cfg):
    """Settings for the browser. Secrets are never sent, only whether they are set."""
    out = {}
    for path, typ in FIELDS.items():
        v = get_path(cfg, path, DEFAULTS.get(path))
        if typ == "secret":
            out[path] = {"secret": True, "hint": _hint(v)}
        elif typ == "list":
            out[path] = ", ".join(v or [])
        else:
            out[path] = v
    return out


def coerce(typ, v):
    if typ == "bool":
        return bool(v) if not isinstance(v, str) else v.lower() in ("1", "true", "yes", "on")
    if typ == "int":
        return int(v)
    if typ == "float":
        return float(v)
    if typ == "list":
        return [x.strip() for x in (v if isinstance(v, list) else str(v).replace("\n", ",").split(",")) if x.strip()]
    return "" if v is None else str(v).strip()


def merge(cfg, incoming):
    """Return (new_cfg, changed_paths). Empty secret fields keep the saved value."""
    import copy
    new = copy.deepcopy(cfg)
    changed = []
    errors = []
    for path, v in (incoming or {}).items():
        typ = FIELDS.get(path)
        if not typ:
            continue
        if typ in ("secret", "int", "float") and (v is None or str(v).strip() == ""):
            continue   # blank secret = keep saved value; blank number = leave unchanged
        try:
            val = coerce(typ, v)
        except (TypeError, ValueError):
            errors.append(f"{path}: invalid {typ}")
            continue
        if get_path(new, path) != val:
            set_path(new, path, val)
            changed.append(path)
    if get_path(new, "platform", "classic") not in ("classic", "new"):
        errors.append("platform must be classic or new")
    if get_path(new, "mode") not in ("mock", "central"):
        errors.append("mode must be mock or central")
    if get_path(new, "collector.interval_minutes", 120) < 5:
        errors.append("interval must be at least 5 minutes")
    if get_path(new, "collector.consecutive_increases", 3) < 1:
        errors.append("consecutive increases must be at least 1")
    if "{radio}" not in str(get_path(new, "collector.attribute.command_template", "{radio}")):
        errors.append("command template must contain {radio}")
    return new, changed, errors


def save(cfg, path):
    if not path:
        return
    if os.path.exists(path):
        shutil.copy2(path, path + ".bak")
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(f"# Saved from the aruba-watch dashboard {time.strftime('%Y-%m-%d %H:%M:%S')}\n")
        yaml.safe_dump(cfg, f, sort_keys=False, allow_unicode=True)
    os.replace(tmp, path)
    try:
        os.chmod(path, 0o600)   # contains secrets
    except OSError:
        pass


def replace_in_place(dst, src):
    """Update nested dicts in place so objects holding references see the new values."""
    for k in list(dst.keys()):
        if k not in src:
            del dst[k]
    for k, v in src.items():
        if isinstance(v, dict) and isinstance(dst.get(k), dict):
            replace_in_place(dst[k], v)
        else:
            dst[k] = v
