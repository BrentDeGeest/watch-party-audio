"""Phone remotes: a small web page for phones on the same Wi-Fi.

Each person gets their own secret link (the QR code on their card). That link can
only see and change that person's own sound. The laptop's control panel itself
stays reachable from this laptop only; this is a separate little server that only
runs while "Phone remotes" is on.
"""

import hmac
import ipaddress
import json
import os
import secrets
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import psutil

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
        self.error = None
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
                self._save()
            return self.tokens[pid]

    def forget_removed(self, pids):
        with self.lock:
            gone = [p for p in self.tokens if p not in pids]
            for p in gone:
                del self.tokens[p]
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
        elif not on and self.server:
            s, self.server = self.server, None
            s.shutdown()
            s.server_close()
            self.seen = {}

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
                 "vol": (p["apps"].get(k) or {}).get("vol", 100)} for k, a in st["apps"].items()] if st["apps_supported"] else []
        return {"rev": self.app.rev, "running": bool(cfg.get("running")), "theme": cfg["settings"].get("theme", "calm"),
                "index": [o["id"] for o in cfg["people"]].index(pid), "name": p["name"],
                "me": {k: p.get(k) for k in FIELDS}, "device": (p.get("output") or {}).get("name"),
                "has_mic": bool(p.get("mic")), "mic_muted": bool(self.app.mic_muted.get(pid)),
                "ok": mine.get("output") == "ok", "level": mine.get("level", 0), "mic_db": mine.get("mic_db"),
                "talking": bool(mine.get("talking")), "apps": apps, "people": others}

    def change(self, pid, body):
        k, v = body.get("k"), body.get("v")
        base = ["people", pid]
        if self.app.person(pid).get("off") and k != "off":
            raise ValueError("this card is switched off")
        if k in FIELDS:
            if k == "mic_on" and not self.app.person(pid).get("mic"):
                raise ValueError("no mic picked")
            sets = [[base + [k], FIELDS[k](v)]]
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
        if k in ("mute", "mic_on"):
            on = bool(v) if k == "mic_on" else not v
            self.app.engine.play_fx(pid, "on" if on else "off")


class RemoteServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = False  # on Windows, reuse would let another program share the port

    def handle_error(self, request, client_address):
        pass  # a phone that went to sleep mid-request is normal


class RemoteHandler(BaseHTTPRequestHandler):
    remote = None
    protocol_version = "HTTP/1.1"
    timeout = 20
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
        self._send(404, {"error": "not found"})

    def do_POST(self):
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            n = -1
        if not 0 < n <= 2000:
            self.close_connection = True
            return self._send(413, {"error": "bad size"})
        raw = self.rfile.read(n)
        pid, what = self._route()
        if not pid or what != "set":
            return self._send(404, {"error": "gone"})
        try:
            self.remote.change(pid, json.loads(raw))
            return self._send(200, {"ok": True, "rev": self.remote.app.rev})
        except Exception as e:
            return self._send(400, {"error": str(e)})
