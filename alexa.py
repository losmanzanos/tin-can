#!/usr/bin/env python3
"""Lets Alexa turn Zelda's big screen and her Hatch night light off and on.

An Echo looks for Philips Hue bridges on the home network. This answers as one, with a light
named Zelda's screen, and when <data>/hatch.json says where the Hatch is, one named Zelda's
Hatch (on, off, brightness, color) and a few names for its sound, whose brightness is really the volume. Nothing leaves the house except what Alexa already sends. Newer
Echoes only talk to port 80, so the service gets permission for that one port and runs as the
normal user (zelda-alexa.service). Standard library only."""
import argparse
import colorsys
import json
import os
import re
import socket
import struct
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import bedtime
import hatch

NAMES = {"1": "Zelda's screen", "2": "Zelda's Hatch", "3": "Hatch sound",
         "4": "Hatch volume", "5": "Zelda's Hatch volume"}     # 3, 4 and 5 are the same thing, for however it gets said
USER = "zeldascreen"
MAC = "001788a7c31e"                      # made up, but fixed, so Alexa keeps the same device
BRIDGE = (MAC[:6] + "fffe" + MAC[6:]).upper()
UDN = "2f402f80-da50-11e1-9b23-" + MAC
ASKED = {"on": None, "at": 0}
SEEN = set()
LATEST = {}                               # light -> (when, what Alexa asked for)
COLOR = {"rgb": None, "as": {}}           # the Hatch's color, and exactly how Alexa asked for it


def log(*a):
    print(*a, flush=True)


def lit():
    # Alexa checks right after a command; repeat what it asked for so it doesn't complain
    if time.time() - ASKED["at"] < 8:
        return ASKED["on"]
    return bedtime.is_lit(A.data)


def light(n):
    state = {"alert": "none", "mode": "homeautomation", "reachable": True}
    kind, model, product = "Dimmable light", "LWB010", "Hue white lamp"
    if n == "1":
        on = lit()
        level = 254 if on else 0
    else:
        h = HATCH.now()
        on, level = h["on"], max(1, min(254, h["bright"]))
        if n == "2":
            kind, model, product = "Extended color light", "LCT015", "Hue color lamp"
            hue, sat, _ = colorsys.rgb_to_hsv(*(v / 255 for v in h["rgb"]))
            state.update(hue=int(hue * 65535), sat=int(sat * 254), xy=[0.3127, 0.329], ct=366, effect="none", colormode="hs")
            if COLOR["rgb"] == tuple(h["rgb"]):
                state.update(COLOR["as"])
        else:
            on, level = on and h["track"] > 0, max(1, min(254, h["volume"]))
    state = {"on": on, "bri": level, **state}
    # Alexa checks right after a command, and says the light is having issues unless it reads back exactly
    # what she asked for (a rounded color isn't close enough)
    when, asked = LATEST.get(n, (0, {}))
    if time.time() - when < 8:
        state.update({k: v for k, v in asked.items() if k in state})
    return {"state": state, "type": kind, "name": NAMES[n], "modelid": model,
            "manufacturername": "Philips", "productname": product,
            "uniqueid": "00:17:88:01:00:a7:c3:%s-0b" % ("", "1e", "1f", "20", "21", "22")[int(n)], "swversion": "1.15.0_r18729"}


def lights():
    return {n: light(n) for n in NAMES if n == "1" or HATCH.mac}


def config():
    return {"name": "Zelda's Pi", "bridgeid": BRIDGE, "modelid": "BSB002", "mac": ":".join(re.findall("..", MAC)),
            "swversion": "1935144020", "apiversion": "1.35.0", "ipaddress": A.ip, "linkbutton": True,
            "whitelist": {USER: {"name": "echo"}}}


def description():
    return f"""<?xml version="1.0" encoding="UTF-8" ?>
<root xmlns="urn:schemas-upnp-org:device-1-0"><specVersion><major>1</major><minor>0</minor></specVersion>
<URLBase>http://{A.ip}:{A.port}/</URLBase><device><deviceType>urn:schemas-upnp-org:device:Basic:1</deviceType>
<friendlyName>Philips hue ({A.ip})</friendlyName><manufacturer>Royal Philips Electronics</manufacturer>
<manufacturerURL>http://www.philips.com</manufacturerURL><modelDescription>Philips hue Personal Wireless Lighting</modelDescription>
<modelName>Philips hue bridge 2015</modelName><modelNumber>BSB002</modelNumber><modelURL>http://www.meethue.com</modelURL>
<serialNumber>{MAC}</serialNumber><UDN>uuid:{UDN}</UDN></device></root>"""


class Hue(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    timeout = 20

    def reply(self, obj, code=200):
        xml = isinstance(obj, str)
        body = obj.encode() if xml else json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "text/xml" if xml else "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def body(self):
        try:
            return json.loads(self.rfile.read(min(int(self.headers.get("Content-Length") or 0), 4096)) or b"{}")
        except ValueError:
            return {}

    def do_GET(self):
        p = self.path.split("?")[0].rstrip("/")
        parts = p.strip("/").split("/")
        if p == "/description.xml":
            return self.reply(description())
        if parts[0] != "api":
            return self.reply({}, 404)
        rest = parts[2:]
        if parts[1:] == ["config"] or rest == ["config"]:
            return self.reply(config())
        if not rest:
            return self.reply({"lights": lights(), "groups": {}, "config": config()})
        if rest == ["lights"]:
            return self.reply(lights())
        if len(rest) == 2 and rest[0] == "lights" and rest[1] in lights():
            return self.reply(light(rest[1]))
        return self.reply({})

    def do_POST(self):
        self.body()
        if self.path.rstrip("/") == "/api":
            log("an Echo is pairing:", self.client_address[0])
            return self.reply([{"success": {"username": USER}}])
        self.reply({}, 404)

    def do_PUT(self):
        b = self.body()
        m = re.match(r"^/api/[^/]+/lights/([1-5])/state/?$", self.path)
        if not m or (m[1] != "1" and not HATCH.mac):
            return self.reply({}, 404)
        n = m[1]
        on = b.get("on") if isinstance(b.get("on"), bool) else None
        if n != "1":
            bri = b.get("bri")
            bri = max(0, min(254, int(bri))) if isinstance(bri, (int, float)) and not isinstance(bri, bool) else None
            rgb = hatch.color(b) if n == "2" else None
            if bri == 0:
                on, bri = False, None
            elif (bri or rgb) and on is None:
                on = True                    # "set Zelda's Hatch to 30 percent" while it's off
            if on is not None:
                log("Alexa asked for", NAMES[n], "on" if on else "off", bri or "", rgb or "", "from", self.client_address[0])
                before = LATEST.get(n, (0, {}))
                LATEST[n] = (time.time(), {**(before[1] if time.time() - before[0] < 8 and on else {}), **b, "on": on})
                if rgb:
                    how = {k: b[k] for k in ("hue", "sat", "xy", "ct") if k in b}
                    COLOR.update({"rgb": rgb, "as": {**how, "colormode": "xy" if "xy" in b else "ct" if "ct" in b else "hs"}})
                HATCH.set_light(on, bri, rgb) if n == "2" else HATCH.set_sound(on, bri)
            return self.reply([{"success": {f"/lights/{n}/state/{k}": v}} for k, v in b.items()])
        if on is None and isinstance(b.get("bri"), (int, float)):
            on = b["bri"] > 0
        if on is not None:
            bedtime.set_off(A.data, not on)
            ASKED.update(on=on, at=time.time())
            log("Alexa turned her screen", "on" if on else "off", "from", self.client_address[0])
        self.reply([{"success": {f"/lights/1/state/{k}": v}} for k, v in b.items()])

    def log_message(self, fmt, *a):
        # Echoes re-check the light all day; only the first of each kind of request is worth keeping
        what = (self.client_address[0], getattr(self, "requestline", ""))
        if what not in SEEN and len(SEEN) < 300:
            SEEN.add(what)
            log("asked:", *what)


def discovery():
    """Answer when an Echo asks the network who's out there."""
    while True:
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            s.bind(("", 1900))
            s.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP,
                         struct.pack("4s4s", socket.inet_aton("239.255.255.250"), socket.inet_aton(A.ip)))
            s.settimeout(300)          # rejoin now and then, in case the Wi-Fi dropped
            until = time.time() + 300
            while time.time() < until:
                data, who = s.recvfrom(2048)
                q = data.decode("latin-1").lower()
                if not q.startswith("m-search") or "ssdp:discover" not in q:
                    continue
                if not any(x in q for x in ("ssdp:all", "upnp:rootdevice", "device:basic:1")):
                    continue
                for st, usn in (("upnp:rootdevice", f"uuid:{UDN}::upnp:rootdevice"),
                                ("urn:schemas-upnp-org:device:basic:1", f"uuid:{UDN}")):
                    s.sendto((f"HTTP/1.1 200 OK\r\nHOST: 239.255.255.250:1900\r\nEXT:\r\nCACHE-CONTROL: max-age=100\r\n"
                              f"LOCATION: http://{A.ip}:{A.port}/description.xml\r\n"
                              f"SERVER: FreeRTOS/6.0.5, UPnP/1.0, IpBridge/1.17.0\r\nhue-bridgeid: {BRIDGE}\r\n"
                              f"ST: {st}\r\nUSN: {usn}\r\n\r\n").encode(), who)
        except socket.timeout:
            pass
        except OSError as e:
            log("discovery:", e)
            time.sleep(10)
        finally:
            try:
                s.close()
            except Exception:
                pass


def my_ip():
    while True:                        # at boot the Wi-Fi may not be up yet
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                s.connect(("192.168.68.1", 9))
                return s.getsockname()[0]
        except OSError:
            time.sleep(5)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--data", default=os.path.expanduser("~/zelda-phone-data"))
    ap.add_argument("--port", type=int, default=80)
    ap.add_argument("--ip")
    A = ap.parse_args()
    HATCH = hatch.Hatch(A.data)
    A.ip = A.ip or my_ip()
    threading.Thread(target=discovery, daemon=True).start()
    log("answering Alexa as", ", ".join(NAMES[n] for n in lights()), f"on {A.ip}:{A.port}")
    ThreadingHTTPServer(("", A.port), Hue).serve_forever()
