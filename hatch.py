"""Zelda's Hatch Rest night light, over Bluetooth from the Pi in her room.

The Hatch talks to one device at a time and hides from the rest while it does, so every command
here connects, does its thing in a fraction of a second and lets go. That leaves it free for the
Hatch app and the watch app. Its address lives in <data>/hatch.json ({"mac": "..."}), not here.
Uses gatttool, which comes with the Pi's Bluetooth package."""
import json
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


class Hatch:
    def __init__(self, data):
        self.data = data
        try:
            with open(f"{data}/hatch.json") as f:
                self.mac = json.load(f)["mac"]
        except (OSError, ValueError, KeyError):
            self.mac = None
        self.radio = threading.Lock()   # one conversation at a time
        self.state, self.at = None, 0
        self.wanted, self.job = None, 0
        self.plain_on = 0
        self.checking = False
        self.misses, self.reset_at = 0, 0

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

    def set(self, on=None, bright=None):
        """Returns at once; the work happens behind the scenes, with retries. The latest request wins."""
        # The first time Alexa turns it on she adds "and 100 percent" a second later, because she hasn't
        # learned its brightness yet. At bedtime that's blinding, so keep the setting it had.
        now = time.time()
        if on and bright == 254 and now - self.plain_on < 4:
            log("ignored the 100 percent Alexa adds to a plain on")
            return
        self.plain_on = now if on and bright is None else 0
        self.job += 1
        self.wanted = {"on": on if on is not None else True, "bright": bright, "at": time.time()}
        threading.Thread(target=self._apply, args=(self.job, on, bright), daemon=True).start()

    def _apply(self, job, on, bright):
        with self.radio:
            began, tries = time.time(), 0
            while time.time() - began < 75:
                if job != self.job:
                    return                      # something newer was asked for
                tries += 1
                ok = True
                if bright is not None and on is not False:
                    now = self._read()
                    ok = bool(now) and self._say("SC%02X%02X%02X%02X" % (*now["rgb"], bright))
                if ok and on is not None:
                    ok = self._say("SI01" if on else "SI00")
                sent = time.time()
                while ok and time.time() - sent < CONFIRM and job == self.job:
                    time.sleep(0.6)             # the Hatch obeys at once but reports it a second or so later
                    s = self._read()
                    if s and (on is None or s["on"] == on) and (bright is None or on is False or s["bright"] == bright):
                        self.wanted = None
                        self._result(True)
                        log("on" if s["on"] else "off", "brightness", s["bright"], f"(try {tries}, {time.time() - began:.1f} s)")
                        return
                if tries % 3 == 0 and self._result(False):
                    time.sleep(12)
                time.sleep(min(tries, 4))
            self.wanted = None
            log("gave up after", tries, "tries")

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
        if time.time() - self.at > FRESH and not self.checking and not self.wanted:
            self.checking = True
            threading.Thread(target=self._check, daemon=True).start()
        s = dict(self.state or {"on": False, "bright": 128})
        w = self.wanted
        if w:
            s["on"] = w["on"]
            if w["bright"] is not None:
                s["bright"] = w["bright"]
        return s
