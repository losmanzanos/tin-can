"""Early bedtime: her big screen goes dark and Tinny starts its bedtime, both until their own next
morning. Shared by the keypad (paint.py) and Alexa (alexa.py); the admin page writes the same
tonight.json, so all three always agree. Standard library only."""
import datetime as dt
import json
import os
import re
import tempfile
import time

TIME_RE = re.compile(r"^([01][0-9]|2[0-3]):[0-5][0-9]$")


def _read(path):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def _next(hm, now=None):
    now = now or dt.datetime.now()
    at = now.replace(hour=int(hm[:2]), minute=int(hm[3:]), second=0, microsecond=0)
    return int((at if at > now else at + dt.timedelta(days=1)).timestamp())


def _times(data):
    doc = _read(f"{data}/contacts.json")
    s, t = doc.get("screen") or {}, doc.get("tinny") or {}
    ok = lambda v, d: v if TIME_RE.match(str(v or "")) else d
    on = ok(s.get("on"), "08:00")
    return on, ok(s.get("off"), "20:00"), ok(t.get("wake"), on)


def is_off_early(data):
    return _read(f"{data}/tonight.json").get("bigOffUntil", 0) > time.time()


def is_lit(data):
    """Is the big screen on right now?"""
    on, off, _ = _times(data)
    hm = time.strftime("%H:%M")
    day = on == off or (on <= hm < off if on < off else hm >= on or hm < off)
    return day and not is_off_early(data)


def set_off(data, off):
    """off=True: goodnight now. off=False: undo it (the normal night hours still apply)."""
    on, _, wake = _times(data)
    t = _read(f"{data}/tonight.json")
    t["bigOffUntil"] = _next(on) if off else 0
    t["tinnyBedFrom"] = int(time.time()) if off else 0
    t["tinnyBedUntil"] = _next(wake) if off else 0
    fd, tmp = tempfile.mkstemp(dir=data, prefix=".tonight-")
    with os.fdopen(fd, "w") as f:
        json.dump(t, f)
    os.chmod(tmp, 0o644)
    os.replace(tmp, f"{data}/tonight.json")
