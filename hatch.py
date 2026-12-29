"""Zelda's Hatch Rest night light, over Bluetooth from the Pi in her room.

The Hatch talks to one device at a time and hides from the rest while it does, so every command
here connects, does its thing in a fraction of a second and lets go. That leaves it free for the
Hatch app and the watch app. Its address lives in <data>/hatch.json ({"mac": "..."}), not here.
Uses gatttool, which comes with the Pi's Bluetooth package."""
import colorsys
import json
import os
import subprocess
import threading
import time

WRITE, STATE = "0x0012", "0x0018"      # the Hatch's command and current-state handles
CONFIRM = 5                            # seconds to wait for it to report a change before sending again
FRESH = 45                             # seconds before a remembered state is worth asking about again


def log(*a):
    print("hatch:", *a, flush=True)


def parse(raw):
    """T + 4 bytes of clock, C + red green blue brightness, S + track volume, P + power."""
    if len(raw) < 15 or raw[0] != 0x54 or raw[5] != 0x43 or raw[10] != 0x53 or raw[13] != 0x50:
        return None
    return {"on": not raw[14] & 0xC0, "rgb": tuple(raw[6:9]), "bright": raw[9], "track": raw[11], "volume": raw[12]}


def color(b):
    """The red, green, blue Alexa is asking for in a Hue-style request, or None."""
    num = lambda v: isinstance(v, (int, float)) and not isinstance(v, bool)
    rgb = None
    if num(b.get("hue")) or num(b.get("sat")):
        h, s = b.get("hue", 0), b.get("sat", 254)
        rgb = colorsys.hsv_to_rgb((h % 65536) / 65536, max(0, min(254, s)) / 254, 1)
    elif isinstance(b.get("xy"), list) and len(b["xy"]) == 2 and all(map(num, b["xy"])) and b["xy"][1] > 0:
        x, y = b["xy"]
        X, Z = x / y, (1 - x - y) / y
        rgb = [max(0, v) for v in (X * 1.656492 - 0.354851 - Z * 0.255038, -X * 0.707196 + 1.655397 + Z * 0.036152,
                                   X * 0.051713 - 0.121364 + Z * 1.011530)]
        top = max(rgb) or 1
        rgb = [(v / top) ** (1 / 2.2) for v in rgb]
    elif num(b.get("ct")):                    # 153 cool white ... 500 candlelight
        t = (max(153, min(500, b["ct"])) - 153) / 347
        rgb = (1, 1 - 0.45 * t, 1 - 0.85 * t)
    if rgb is None:
        return None
    out = tuple(round(v * 255) for v in rgb)
    return (255, 255, 255) if out == (254, 254, 254) else out     # 254 three times means "rainbow" to the Hatch


class Hatch:
    def __init__(self, data):
        self.data = data
        self.mac = self._load("hatch.json").get("mac")
        self.muted = self._load("hatch-sound.json").get("track", 0)   # what was playing before "Hatch sound" went off
        self.radio = threading.Lock()   # one conversation at a time
        self.desk = threading.Lock()    # guards want and busy
        self.state, self.at = None, 0
        self.want, self.busy, self.asked = {}, False, 0
        self.plain_on = {}
        self.checking = False
        self.misses, self.reset_at = 0, 0

    def _load(self, name):
        try:
            with open(f"{self.data}/{name}") as f:
                d = json.load(f)
                return d if isinstance(d, dict) else {}
        except (OSError, ValueError):
            return {}

    def _mute(self, track):
        self.muted = track
        try:
            tmp = f"{self.data}/.hatch-sound"
            with open(tmp, "w") as f:
                json.dump({"track": track}, f)
            os.replace(tmp, f"{self.data}/hatch-sound.json")
        except OSError as e:
            log(e)

    def _tool(self, *a):
        try:
            r = subprocess.run(["timeout", "-k", "1", "8", "gatttool", "-b", self.mac, "-t", "random", *a],
                               capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=12)
            return r.stdout + r.stderr
        except (OSError, subprocess.SubprocessError) as e:
            return repr(e)

    def _read(self):
        out = self._tool("--char-read", "-a", STATE)
        try:
            s = parse(bytes.fromhex(out.split("descriptor:")[1].strip()))
        except (IndexError, ValueError):
            s = None
        if s:
            self.state, self.at = s, time.time()
        return s

    def _say(self, text):
        return "successfully" in self._tool("--char-write-req", "-a", WRITE, "-n", text.encode().hex())

    def _result(self, ok):
        """Two failed rounds in a row usually means the Pi's Bluetooth is stuck: ask for a restart of it.
        zelda-bluetooth-reset.path (set up by install.sh) watches for this file."""
        self.misses = 0 if ok else self.misses + 1
        if self.misses >= 2 and time.time() - self.reset_at > 900:
            self.reset_at = time.time()
            log("no answer: restarting Bluetooth")
            try:
                with open(f"{self.data}/bluetooth-reset", "w") as f:
                    f.write(str(int(time.time())))
            except OSError as e:
                log(e)
            return True
        return False

    def _surprise(self, which, on, level):
        """The first time Alexa turns something on she adds "and 100 percent" a second later, because she
        hasn't learned its level yet. At bedtime that's blinding, or deafening, so keep the level it had."""
        now = time.time()
        if on and level == 254 and now - self.plain_on.get(which, 0) < 4:
            log("ignored the 100 percent Alexa adds to a plain on")
            return True
        self.plain_on[which] = now if on and level is None else 0
        return False

    def set_light(self, on, bright=None, rgb=None):
        if rgb is None and self._surprise("light", on, bright):
            return
        w = {"on": on}
        if on:
            if bright is not None:
                w["bright"] = bright
            if rgb is not None:
                w["rgb"] = rgb
            if self.muted and not self.now()["on"]:
                w["track"] = self.muted         # turning the Hatch on always brings its sound back
        self._ask(w)

    def set_sound(self, on, volume=None):
        if self._surprise("sound", on, volume):
            return
        s = self.now()
        if on:
            w = {"on": True, "track": s["track"] or self.muted or 3}      # 3 is pink noise
            if volume is not None:
                w["volume"] = volume
            self._ask(w)
        elif s["on"] and s["track"]:
            self._mute(s["track"])
            self._ask({"track": 0})             # the light stays as it is

    def _ask(self, w):
        """Returns at once; the work happens behind the scenes, with retries. Newer requests add to
        or replace what's still waiting."""
        with self.desk:
            self.want.update(w)
            self.asked = time.time()
            if self.busy:
                return
            self.busy = True
        threading.Thread(target=self._work, daemon=True).start()

    def _send(self, w):
        """Everything asked for, in an order that never flashes the old color or blares the old volume."""
        say = []
        if "bright" in w or "rgb" in w:
            now = self._read()
            if not now:
                return False
            say.append("SC%02X%02X%02X%02X" % (*w.get("rgb", now["rgb"]), w.get("bright", now["bright"])))
        if "volume" in w:
            say.append("SV%02X" % w["volume"])
        if "track" in w:
            say.append("SN%02X" % w["track"])
        if "on" in w:
            say.append("SI01" if w["on"] else "SI00")
        return all(self._say(x) for x in say)

    def _work(self):
        with self.radio:
            began, tries = time.time(), 0
            while True:
                with self.desk:
                    if not self.want or time.time() - self.asked > 75:
                        if self.want:
                            log("gave up after", tries, "tries:", self.want)
                        self.want, self.busy = {}, False
                        return
                    w = dict(self.want)
                tries += 1
                ok, done = self._send(w), False
                sent = time.time()
                while ok and not done and time.time() - sent < CONFIRM:
                    time.sleep(0.6)             # the Hatch obeys at once but reports it a second or so later
                    s = self._read()
                    done = bool(s) and all(s[k] == v for k, v in w.items())
                if done:
                    with self.desk:
                        self.want = {k: v for k, v in self.want.items() if w.get(k) != v}
                    self._result(True)
                    if s["on"] and s["track"] and self.muted:
                        self._mute(0)
                    log("on" if s["on"] else "off", "color %02X%02X%02X" % s["rgb"], "brightness", s["bright"], "track", s["track"],
                        "volume", s["volume"], f"(try {tries}, {time.time() - began:.1f} s)")
                    began, tries = time.time(), 0
                    continue
                if tries % 3 == 0 and self._result(False):
                    time.sleep(12)
                time.sleep(min(tries, 4))

    def _check(self):
        try:
            with self.radio:
                for i in range(3):
                    if self._read():
                        self._result(True)
                        return
                    time.sleep(2)
                self._result(False)
                self.at = time.time()           # don't hammer it; it may be busy with the phone or watch
        finally:
            self.checking = False

    def now(self):
        """The last known state, with anything just asked for on top. Never waits on Bluetooth."""
        with self.desk:
            want = dict(self.want)
        if time.time() - self.at > FRESH and not self.checking and not want:
            self.checking = True
            threading.Thread(target=self._check, daemon=True).start()
        return {"on": False, "bright": 8, "rgb": (255, 255, 255), "track": 0, "volume": 64, **(self.state or {}), **want}
