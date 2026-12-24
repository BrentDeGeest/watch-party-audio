"""Phone remotes: a small web page for phones on the same Wi-Fi.

Each person gets their own secret link (the QR code on their card). That link can
only see and change that person's own sound and place in the Discord call, plus the
volume of the room speakers and of each program (not for guests). The laptop's control panel itself
stays reachable from this laptop only; this is a separate little server that only
runs while "Phone remotes" is on.
"""

import hmac
import ipaddress
import json
import os
import secrets
import socket
import ssl
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import psutil

import phoneaudio
import qr

HERE = os.path.dirname(os.path.abspath(__file__))
SKIP = ("vethernet", "virtualbox", "vmware", "loopback", "docker", "wsl")

# what a phone may change: name -> check that returns a clean value or raises
_num = lambda lo, hi: lambda v: max(lo, min(hi, int(v)))
_flag = lambda v: bool(v)


def _echo(v):
    if v not in ("off", "light", "strong"):
        raise ValueError("unknown echo level")
    return v


FIELDS = {"off": _flag, "volume": _num(0, 150), "mute": _flag, "boost": _flag, "mic_on": _flag, "mic_vol": _num(0, 200),
          "echo": _echo, "delay": _num(0, 600), "hear_media": _flag, "media_vol": _num(0, 150)}


def lan_addresses():
    """This laptop's addresses on home networks, the one that reaches the internet first."""
    found = []
    try:
        stats = psutil.net_if_stats()
        for name, addrs in psutil.net_if_addrs().items():
            if not stats.get(name) or not stats[name].isup or any(s in name.lower() for s in SKIP):
                continue
            for a in addrs:
                if a.family == socket.AF_INET:
                    ip = ipaddress.ip_address(a.address)
                    if ip.is_private and not ip.is_loopback and not ip.is_link_local:
                        found.append(a.address)
    except Exception:
        pass
    try:  # nothing is sent: this only asks Windows which address it would use
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("192.0.2.1", 9))
            first = s.getsockname()[0]
        found.sort(key=lambda a: a != first)
    except Exception:
        pass
    return found


class Remote:
    def __init__(self, app, port, data_dir):
        self.app, self.port = app, port
        self.path = os.path.join(data_dir, "remotes.json")
        self.lock = threading.Lock()
        self.server = None
        self.secure = None  # the same page over https, only once someone wants to use their phone's mic
        self.secure_lock = threading.Lock()
        self.cert = os.path.join(data_dir, "phone-page.pem")
        self.error = None
        self.alone = {}     # (person id, "output" or "mic") -> since when their phone is gone
        self.returned = {}  # (person id, "output" or "mic") -> what it was given back to, and if the mic was on
        self.seen = {}  # person id -> last time their phone asked for something
        try:
            with open(self.path, encoding="utf-8") as f:
                self.tokens = {str(k): str(v) for k, v in json.load(f).items()}
        except Exception:
            self.tokens = {}

    # --- codes -------------------------------------------------------------
    def token(self, pid, fresh=False):
        with self.lock:
            if fresh or pid not in self.tokens:
                self.tokens[pid] = secrets.token_urlsafe(16)
                self.seen.pop(pid, None)
                phoneaudio.drop(pid)
                self._save()
            return self.tokens[pid]

    def forget_removed(self, pids):
        with self.lock:
            gone = [p for p in self.tokens if p not in pids]
            for p in gone:
                del self.tokens[p]
                phoneaudio.drop(p)
            if gone:
                self._save()

    def _save(self):
        with open(self.path, "w", encoding="utf-8") as f:
            json.dump(self.tokens, f)

    def who(self, token):
        match = None
        with self.lock:
            for pid, t in self.tokens.items():
                if hmac.compare_digest(t.encode(), token.encode()):
                    match = pid
        return match if match and self.app.person(match) else None

    def link(self, pid, fresh=False):
        """What the panel shows for one person: the address and its QR code."""
        token = self.token(pid, fresh)
        links = [f"http://{ip}:{self.port}/r/{token}" for ip in lan_addresses()]
        return {"ok": bool(links), "links": [{"url": u, "qr": qr.svg(u)} for u in links],
                "error": self.error or (None if links else "This laptop isn't on a Wi-Fi or home network right now.")}

    # --- server on/off -----------------------------------------------------
    def update(self, on):
        if on and not self.server:
            try:
                handler = type("Handler", (RemoteHandler,), {"remote": self})
                self.server = RemoteServer(("0.0.0.0", self.port), handler)
                threading.Thread(target=self.server.serve_forever, daemon=True, name="remote").start()
                self.error = None
            except OSError as e:
                self.error = f"Phone remotes couldn't start: {e}"
            if self.server and os.path.exists(self.cert):  # someone used it before: their saved page must work
                threading.Thread(target=self.start_secure, daemon=True).start()
        elif not on and self.server:
            with self.secure_lock:  # together, so a phone can't open the secure page again in between
                servers = [self.secure, self.server]
                self.secure = self.server = None
            for s in filter(None, servers):
                s.shutdown()
                s.server_close()
            phoneaudio.drop_all()
            self.seen = {}

    def start_secure(self):
        """Opens the https page. Returns its port, or None."""
        with self.secure_lock:
            if self.secure or not self.server:
                return self.secure and self.port + 1
            try:
                old = os.path.exists(self.cert) and time.time() - os.path.getmtime(self.cert) > 700 * 86400
                if old or not os.path.exists(self.cert):
                    subprocess.run([sys.executable, os.path.join(HERE, "phonecert.py"), self.cert, *lan_addresses()],
                                   check=True, timeout=60, creationflags=subprocess.CREATE_NO_WINDOW)
                ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
                ctx.minimum_version = ssl.TLSVersion.TLSv1_2
                ctx.load_cert_chain(self.cert)
                srv = RemoteServer(("0.0.0.0", self.port + 1), type("Handler", (RemoteHandler,), {"remote": self}))
                # the handshake happens in each phone's own thread, so a slow one can't block the rest
                srv.socket = ctx.wrap_socket(srv.socket, server_side=True, do_handshake_on_connect=False)
                threading.Thread(target=srv.serve_forever, daemon=True, name="remote-secure").start()
                self.secure = srv
                return self.port + 1
            except Exception as e:
                print("secure phone page:", e, flush=True)
                return None

    def give_back(self, wait=20):
        """A phone that's gone (battery, Wi-Fi, page closed) gives the sound back to the headphones."""
        for p in list(self.app.config.get("people", [])):
            for what, here in (("output", phoneaudio.listening), ("mic", phoneaudio.talking)):
                at, dev = (p["id"], what), (p.get(what) or {}).get("id")
                if not phoneaudio.is_phone(dev) or not p.get(what + "_before") or (self.server and here(dev)):
                    self.alone.pop(at, None)
                    continue
                since = self.alone.setdefault(at, time.time())
                if self.server and time.time() - since < wait:
                    continue
                self.alone.pop(at, None)
                sets = self.phone_as(p["id"], what, False)
                if what == "mic":  # nobody is there to see it: never switch another mic on
                    sets[-1][1] = False
                was_on = bool(p.get("mic_on"))
                self.app.patch({"set": sets})
                self.returned[at] = (p[what + "_before"].get("id"), was_on)

    def was_phone(self, p, what):
        """Given back because the phone was gone, and nothing else was picked since."""
        back = self.returned.get((p["id"], what))
        return bool(back) and back[0] == (p.get(what) or {}).get("id")

    def phone_as(self, pid, what, on):
        """The phone takes over someone's headphones ("output") or microphone ("mic"), and gives them back."""
        p, base, before = self.app.person(pid), ["people", pid], what + "_before"
        now = p.get(what) or None
        mine = phoneaudio.is_phone((now or {}).get("id"))
        sets = []
        if on and not mine:
            sets = [[base + [before], now], [base + [what], phoneaudio.device(pid, p["name"])]]
            if what == "mic":
                sets += [[base + ["mic_on_before"], bool(p.get("mic_on"))]]
        elif not on and mine:
            sets = [[base + [what], p.get(before)]]
            if what == "mic":
                sets += [[base + ["mic_on"], bool(p.get("mic_on_before") and p.get(before))]]
        if on and what == "mic":  # a muted phone that lost the Wi-Fi comes back muted
            sets += [[base + ["mic_on"], self.returned[(pid, what)][1] if self.was_phone(p, what) else True]]
        self.returned.pop((pid, what), None)
        return sets

    def status(self):
        now = time.time()
        return {"on": bool(self.server), "error": self.error,
                "phones": [p for p, t in list(self.seen.items()) if now - t < 4]}

    # --- what one phone sees and does -----------------------------------------
    def view(self, pid):
        self.seen[pid] = time.time()
        cfg, st = self.app.config, self.app.engine.status()
        p, mine = self.app.person(pid), st["people"].get(pid, {})
        others = [{"id": o["id"], "name": o["name"], "mic": bool(o.get("mic")), "off": bool(o.get("off")),
                   "on": p["hear_voices"] == "all" or o["id"] in p["hear_voices"],
                   "vol": (p.get("hear_vol") or {}).get(o["id"], 100),
                   "talking": bool(st["people"].get(o["id"], {}).get("talking") and o.get("mic_on"))}
                  for o in cfg["people"] if o["id"] != pid and not (o.get("guest") and o.get("off"))]
        apps = [{"key": k, "name": a["name"], "on": (p["apps"].get(k) or {}).get("on") is not False,
                 "vol": (p["apps"].get(k) or {}).get("vol", 100), "mix": a.get("mixer"),
                 "spot": None if k not in st["places"] else "here" if pid in st["places"][k] else "away"}
                for k, a in st["apps"].items()] if st["apps_supported"] else []
        room = cfg.get("room") or {}
        return {"rev": self.app.rev, "running": bool(cfg.get("running")), "theme": cfg["settings"].get("theme", "calm"),
                "index": [o["id"] for o in cfg["people"]].index(pid), "name": p["name"],
                "me": {k: p.get(k) for k in FIELDS}, "device": (p.get("output") or {}).get("name"),
                "phone_output": phoneaudio.is_phone((p.get("output") or {}).get("id")),
                "phone_mic": phoneaudio.is_phone((p.get("mic") or {}).get("id")),
                "output_was": self.was_phone(p, "output"), "mic_was": self.was_phone(p, "mic"),
                "has_mic": bool(p.get("mic")), "mic_muted": bool(self.app.mic_muted.get(pid)),
                "ok": mine.get("output") == "ok", "level": mine.get("level", 0), "mic_db": mine.get("mic_db"),
                "talking": bool(mine.get("talking")), "testing": bool(mine.get("testing")), "apps": apps, "people": others,
                "hear_all": p["hear_voices"] == "all", "call": self.call_view(pid, st), "devices": self.choices(pid),
                "output_id": (p.get("output") or {}).get("id") or "", "mic_id": (p.get("mic") or {}).get("id") or "",
                "mic_name": (p.get("mic") or {}).get("name"), "shared": not p.get("guest"),
                "room": {"volume": room.get("volume", 100), "mute": bool(room.get("mute")), "name": (room.get("output") or {}).get("name")}
                if self.app.auto_active() and room.get("output") and not p.get("guest") else None}

    def in_call(self):
        """Ids of who is picked for the Discord call, whether or not it's on."""
        who, ids = (self.app.config.get("call") or {}).get("people", "all"), [p["id"] for p in self.app.config["people"]]
        return ids if who == "all" else [i for i in ids if i in who]

    def call_view(self, pid, st):
        cfg = self.app.config
        if not self.app.devices.get("call_cable"):
            return None
        on, who = bool((cfg.get("call") or {}).get("on")), self.in_call()
        return {"in": on and pid in who, "discord": bool(self.app.discord_listens), "level": st["call"]["level"] if on else 0,
                "with": [p["name"] for p in cfg["people"] if on and p["id"] in who and p["id"] != pid
                         and not p.get("off") and p.get("mic") and p.get("mic_on")]}

    def choices(self, pid):
        """Headphones and mics to pick from. Never a virtual device (it could end up in the call), and
        never a mic that's on someone else's card: a phone could put that person in the call."""
        d, src = self.app.devices, (self.app.effective().get("source") or {}).get("id")
        cable = d.get("call_cable") or {}
        own = {src, cable.get("id"), (cable.get("mic") or {}).get("id")}
        taken = {(p.get("mic") or {}).get("id") for p in self.app.config["people"] if p["id"] != pid}
        taken.discard((self.app.person(pid).get("mic") or {}).get("id"))  # shared on the laptop: that's fine
        return {"output": [{"id": s["id"], "name": s["name"]} for s in d["speakers"] if s["id"] not in own and not s["handsfree"] and not s.get("virtual")],
                "mic": [{"id": m["id"], "name": m["name"] + (" (phone-call quality)" if m["handsfree"] else "")}
                        for m in d["mics"] if m["id"] not in own | taken]}

    def call_sets(self, pid, join):
        """Joining also turns your mic on. When the Discord mic was off, only you go in: a phone
        must never put someone else's mic in a call."""
        me, on, who = self.app.person(pid), bool((self.app.config.get("call") or {}).get("on")), self.in_call()
        if join:
            if not me.get("mic"):
                raise ValueError("pick a mic first")
            who = (who if on else [])
            return [[["call", "people"], who if pid in who else who + [pid]], [["call", "on"], True], [["people", pid, "mic_on"], True]]
        if not on:
            return []
        who = [i for i in who if i != pid]
        return [[["call", "people"], who], [["call", "on"], bool(who)]]

    def change(self, pid, body):
        with self.app.cfg_lock:  # two phones at once: neither may undo the other
            self._change(pid, body)

    def _change(self, pid, body):
        k, v = body.get("k"), body.get("v")
        base = ["people", pid]
        if self.app.person(pid).get("off") and k != "off":
            raise ValueError("this card is switched off")
        if k in ("phone_output", "phone_mic"):
            sets = self.phone_as(pid, k[6:], bool(v))
            if not sets:
                return
        elif k in FIELDS:
            if k == "mic_on" and not self.app.person(pid).get("mic"):
                raise ValueError("no mic picked")
            sets = [[base + [k], FIELDS[k](v)]]
        elif k == "call":
            sets = self.call_sets(pid, bool(v))
            if not sets:
                return
        elif k == "test_mic":
            done = self.app.engine.test_mic(pid, 5.0)
            if not done["ok"]:
                raise ValueError(done["error"])
            return
        elif k in ("output", "mic"):
            pick = next((d for d in self.app.devices["speakers" if k == "output" else "mics"] if d["id"] == v), None)
            if v and (not pick or v not in [d["id"] for d in self.choices(pid)[k]]):
                raise ValueError("that device isn't connected")
            sets = [[base + [k], {"id": pick["id"], "name": pick["name"]} if pick else None]]
            if k == "mic" and not pick:
                sets += [[base + ["mic_on"], False]]
        elif k == "hear_all":
            sets = [[base + ["hear_voices"], "all" if v else []]]
        elif k in ("room_volume", "room_on", "mixer"):
            if self.app.person(pid).get("guest"):
                raise ValueError("guests can't change that")
            if k == "mixer":
                self.app.set_mixer(str(body.get("id")), v)
                return
            sets = [[["room", "volume"], _num(0, 150)(v)] if k == "room_volume" else [["room", "mute"], not v]]
        elif k in ("app_on", "app_vol"):
            key = str(body.get("id"))
            if key not in self.app.engine.apps:
                raise ValueError("unknown app")
            sets = [[base + ["apps", key, k[4:]], _flag(v) if k == "app_on" else _num(0, 150)(v)]]
        elif k in ("hear_on", "hear_vol"):
            other = str(body.get("id"))
            ids = [p["id"] for p in self.app.config["people"] if p["id"] != pid]
            if other not in ids:
                raise ValueError("unknown person")
            if k == "hear_vol":
                sets = [[base + ["hear_vol", other], _num(0, 150)(v)]]
            else:
                now = self.app.person(pid)["hear_voices"]
                on = set(ids if now == "all" else now) & set(ids)
                on = on | {other} if v else on - {other}
                sets = [[base + ["hear_voices"], "all" if len(on) == len(ids) else [i for i in ids if i in on]]]
        else:
            raise ValueError("phones can't change that")
        self.app.patch({"set": sets})
        if k in ("mute", "mic_on", "call"):
            on = not v if k == "mute" else bool(v)
            self.app.engine.play_fx(pid, "on" if on else "off")


class RemoteServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = False  # on Windows, reuse would let another program share the port

    MAX_EACH, MAX_ALL = 24, 72  # connections open at once; one phone uses about six

    def __init__(self, *a):
        self.open, self.open_lock = {}, threading.Lock()
        super().__init__(*a)

    def process_request(self, request, client_address):
        with self.open_lock:
            n = self.open.get(client_address[0], 0)
            full = n >= self.MAX_EACH or sum(self.open.values()) >= self.MAX_ALL
            if not full:
                self.open[client_address[0]] = n + 1
        if full:
            self.shutdown_request(request)
        else:
            super().process_request(request, client_address)

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            with self.open_lock:
                n = self.open.pop(client_address[0], 1) - 1
                if n:
                    self.open[client_address[0]] = n

    def handle_error(self, request, client_address):
        pass  # a phone that went to sleep mid-request is normal


class RemoteHandler(BaseHTTPRequestHandler):
    remote = None
    protocol_version = "HTTP/1.1"
    timeout = 20
    disable_nagle_algorithm = True  # small pieces of sound must leave right away
    server_version, sys_version = "WatchParty", ""

    def log_message(self, *a):
        pass

    def _send(self, code, body, ctype="application/json"):
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", "default-src 'self' 'unsafe-inline'; frame-ancestors 'none'")
        self.end_headers()
        self.wfile.write(data)

    def _route(self):
        parts = self.path.split("?")[0].strip("/").split("/")
        if len(parts) >= 2 and parts[0] == "r" and self.remote.server:
            return self.remote.who(parts[1]), parts[2] if len(parts) > 2 else ""
        return None, None

    def _file(self, name, ctype):
        with open(os.path.join(HERE, "ui", name), "rb") as f:
            self._send(200, f.read(), ctype)

    def do_GET(self):
        if self.path == "/theme.css":
            return self._file("theme.css", "text/css; charset=utf-8")
        if self.path == "/mic.js":
            return self._file("mic.js", "text/javascript; charset=utf-8")
        pid, what = self._route()
        if not pid:
            if what == "":
                return self._send(404, b"<!DOCTYPE html><meta name=viewport content='width=device-width'><title>Watch Party</title>"
                                  b"<body style='font:17px system-ui;background:#121417;color:#d7dbe0;padding:40px 24px;text-align:center'>"
                                  b"<p>This code doesn't work anymore.</p><p>Scan the new QR code on your card in the app.</p>",
                                  "text/html; charset=utf-8")
            return self._send(404, {"error": "gone"})
        if what == "":
            return self._file("remote.html", "text/html; charset=utf-8")
        if what == "state":
            return self._send(200, self.remote.view(pid))
        if what == "secure":
            return self._send(200, {"port": self.remote.start_secure()})
        if what == "listen":
            return self._listen(pid)
        self._send(404, {"error": "not found"})

    def _listen(self, pid):
        """One long download: 48 kHz stereo, 16 bit, for as long as the phone listens."""
        self.close_connection = True
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Connection", "close")
        self.end_headers()
        phone = phoneaudio.phone("phone:" + pid)
        li, token = phone.listen(), self.path.split("/")[2]
        check = time.time()
        try:
            while True:
                data = li.get(1)
                if li.closed or not self.remote.server:
                    return
                if time.time() - check > 2:  # a new code was made, or the person was removed
                    check = time.time()
                    if self.remote.who(token) != pid:
                        return
                self.wfile.write(data or bytes(1920))  # nothing to play yet: silence keeps the line open
        except OSError:
            pass
        finally:
            phone.leave(li)

    def _mic(self, pid, raw):
        """A piece of what the phone's microphone hears: /mic?<session>-<number>-<rate>"""
        session, n, rate = self.path.split("?", 1)[1].split("-")
        if len(session) > 20 or len(raw) % 2 or not 8000 <= int(rate) <= 96000:
            raise ValueError("bad sound")
        if not phoneaudio.is_phone(((self.remote.app.person(pid) or {}).get("mic") or {}).get("id")):
            raise ValueError("another mic was picked on the laptop")
        phoneaudio.phone("phone:" + pid).hear(session, int(n), raw, int(rate))

    def do_POST(self):
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            n = -1
        sound = self.path.split("?")[0].endswith("/mic")
        if not 0 < n <= (40000 if sound else 2000):
            self.close_connection = True
            return self._send(413, {"error": "bad size"})
        pid, what = self._route()
        if not pid or what not in ("set", "mic"):
            self.close_connection = True
            return self._send(404, {"error": "gone"})
        raw = self.rfile.read(n)
        try:
            if what == "mic":
                self._mic(pid, raw)
                return self._send(200, {"ok": True})
            self.remote.change(pid, json.loads(raw))
            return self._send(200, {"ok": True, "rev": self.remote.app.rev})
        except Exception as e:
            return self._send(400, {"error": str(e)})
