"""Watch Party Audio: starts the audio engine and the control panel window.

The panel is a small local web page (only reachable from this laptop)
opened in an Edge app window. Closing the window stops the app.
"""

import json
import os
import shutil
import subprocess
import sys
import threading
import time
import traceback
import urllib.request
import uuid
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import engine as eng  # noqa: E402
import devvol  # noqa: E402  (after engine: import order matters for Windows COM)
import updater  # noqa: E402
from version import APP_NAME, VERSION  # noqa: E402

PORT = int(os.environ.get("WPA_PORT", "8790"))
URL = f"http://127.0.0.1:{PORT}/"
DATA_DIR = os.path.join(os.environ.get("APPDATA") or HERE, "WatchPartyAudio")
CONFIG_PATH = os.path.join(DATA_DIR, "config.json")
os.makedirs(DATA_DIR, exist_ok=True)

if sys.stdout is None:  # started with pythonw: no console, so log to a file
    sys.stdout = sys.stderr = open(os.path.join(DATA_DIR, "log.txt"), "a", encoding="utf-8", buffering=1)


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


def new_person(n):
    return {"id": uuid.uuid4().hex[:8], "name": f"Person {n}", "output": None, "volume": 70,
            "delay": 0, "boost": False, "mute": False, "mic": None, "mic_on": False,
            "hear_media": True, "hear_voices": "all"}


def migrate(cfg):
    """Settings from older versions: talk/listen became mic_on/hear_voices."""
    for p in cfg.get("people", []):
        if "talk" in p:
            p.setdefault("mic_on", p.pop("talk"))
        if "listen" in p:
            p.setdefault("hear_voices", "all" if p.pop("listen") else [])
        p.setdefault("mic_on", False)
        p.setdefault("hear_media", True)
        p.setdefault("hear_voices", "all")
    cfg.setdefault("auto_route", True)
    cfg.setdefault("room", {"output": None, "volume": 100, "delay": 0, "mute": False})
    return cfg


def default_config(devices):
    src = None
    for s in devices["speakers"]:
        if s["id"] == devices.get("default_speaker"):
            src = {"id": s["id"], "name": s["name"]}
    return migrate({"running": True, "source": src, "people": [new_person(1)],
                    "settings": {"voice_volume": 100, "gate_db": -45, "duck": True}})


ROUTE_PATH = os.path.join(DATA_DIR, "routing.json")


class App:
    def __init__(self):
        self.engine = eng.Engine()
        self.devices = {"speakers": [], "mics": [], "default_speaker": None}
        self.route_lock = threading.RLock()
        self.route = self.load_route()
        self.refresh_devices()
        self.config = self.load_config()
        self.update_info = None
        self.update_error = None
        self.route_error = None
        self.last_request = time.time()
        self.closing_at = None
        self.fill_room()
        self.route_tick()
        self.apply()

    def refresh_devices(self):
        try:
            devices = eng.list_devices()
        except Exception as e:
            log("device list failed:", e)
            return False
        changed = [s["id"] for s in devices["speakers"]] != [s["id"] for s in self.devices["speakers"]]
        self.devices = devices
        self.engine.devices = devices["speakers"]
        return changed

    # --- automatic routing ---------------------------------------------------
    # While the app runs, Windows plays into a silent virtual device and the app
    # sends that sound everywhere (room speakers included). routing.json remembers
    # what Windows played on before, so it comes back on close, even after a crash.

    def load_route(self):
        try:
            with open(ROUTE_PATH, encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return {}

    def save_route(self):
        with open(ROUTE_PATH, "w", encoding="utf-8") as f:
            json.dump(self.route, f)

    def virtual(self):
        return eng.pick_virtual(self.devices["speakers"])

    def auto_active(self):
        return bool(self.config.get("auto_route") and self.virtual())

    def effective(self):
        """The config the engine runs: in automatic mode the source is the virtual device."""
        cfg = dict(self.config)
        if self.auto_active():
            v = self.virtual()
            cfg["source"] = {"id": v["id"], "name": v["name"]}
        return cfg

    def apply(self):
        self.engine.apply(self.effective())

    def fill_room(self):
        """First time in automatic mode: the room speakers become whatever Windows played on."""
        room = self.config.setdefault("room", {"output": None, "volume": 100, "delay": 0, "mute": False})
        if not self.auto_active() or (room.get("output") or {}).get("id"):
            return False
        v = self.virtual()
        prev = self.route.get("restore") if self.route.get("routed") else None
        if not prev:
            cur = devvol.default_output_id()
            prev = next(({"id": s["id"], "name": s["name"]} for s in self.devices["speakers"] if s["id"] == cur), None)
        used = {(p.get("output") or {}).get("id") for p in self.config.get("people", [])}
        if prev and prev["id"] != v["id"] and prev["id"] not in used:
            room["output"] = prev
            return True
        return False

    def route_tick(self):
        with self.route_lock:
            v = self.virtual()
            want = self.config.get("running") and self.config.get("auto_route") and v
            if not want:
                self.restore_route()
                return
            cur = devvol.default_output_id()
            if cur and cur != v["id"]:
                name = next((s["name"] for s in self.devices["speakers"] if s["id"] == cur), cur)
                if not self.route.get("routed"):
                    # remember what Windows had before the app took over; later switches
                    # (like Bluetooth headphones connecting) don't replace it
                    self.route = {"routed": True, "restore": {"id": cur, "name": name}}
                    self.save_route()
                try:
                    devvol.set_default_output(v["id"])
                    self.route_error = None
                    log(f"Windows output: {name} -> {v['name']} (app routes the sound)")
                except Exception as e:
                    self.route_error = f"Couldn't switch Windows' output: {e}"
                    log(self.route_error)

    def restore_route(self):
        with self.route_lock:
            if not self.route.get("routed"):
                return
            r = self.route.get("restore") or {}
            try:
                if r.get("id"):
                    devvol.set_default_output(r["id"])
                    log(f"Windows output restored to {r.get('name')}")
            except Exception as e:
                log("couldn't restore Windows output:", e)
            self.route = {"routed": False}
            self.save_route()

    def load_config(self):
        try:
            with open(CONFIG_PATH, encoding="utf-8") as f:
                cfg = json.load(f)
            if isinstance(cfg, dict) and "people" in cfg:
                cfg.setdefault("settings", {"voice_volume": 100, "gate_db": -45, "duck": True})
                return migrate(cfg)
        except FileNotFoundError:
            pass
        except Exception as e:
            log("config unreadable, starting fresh:", e)
        return default_config(self.devices)

    def save_config(self):
        tmp = CONFIG_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self.config, f, indent=2)
        os.replace(tmp, CONFIG_PATH)

    def set_config(self, cfg):
        """Returns True when the server filled something in that the panel should reload."""
        self.config = migrate(cfg)
        changed = self.fill_room()
        self.save_config()
        self.route_tick()
        self.apply()
        return changed

    def state(self):
        auto = self.auto_active()
        src = (self.config.get("source") or {}).get("id")
        v = self.virtual()
        return {"app": APP_NAME, "version": VERSION, "config": self.config, "devices": self.devices,
                "status": self.engine.status(),
                "auto": {"active": auto, "virtual": v, "error": self.route_error},
                "effective_source": self.effective().get("source"),
                "source_volume": devvol.get(src) if (src and not auto) else None,
                "update": self.update_info, "update_error": self.update_error}

    def check_update(self):
        try:
            self.update_info = updater.check()
            self.update_error = None
        except Exception as e:
            self.update_error = f"Couldn't check for updates ({e.__class__.__name__})"
        return self.update_info


APP = None


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _ok_host(self):
        host = (self.headers.get("Host") or "").split(":")[0]
        return host in ("127.0.0.1", "localhost")

    def _send(self, code, body, ctype="application/json"):
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _file(self, name, ctype):
        with open(os.path.join(HERE, "ui", name), "rb") as f:
            self._send(200, f.read(), ctype)

    def do_GET(self):
        if not self._ok_host():
            return self._send(403, {"error": "forbidden"})
        APP.last_request = time.time()
        APP.closing_at = None
        if self.path in ("/", "/index.html"):
            return self._file("index.html", "text/html; charset=utf-8")
        if self.path == "/icon.ico":
            return self._file("icon.ico", "image/x-icon")
        if self.path == "/api/hello":
            return self._send(200, {"app": APP_NAME, "version": VERSION})
        if self.path == "/api/state":
            return self._send(200, APP.state())
        self._send(404, {"error": "not found"})

    def do_POST(self):
        if not self._ok_host():
            return self._send(403, {"error": "forbidden"})
        n = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(n) or b"{}") if n else {}
        APP.last_request = time.time()
        try:
            if self.path == "/api/config":
                APP.closing_at = None
                changed = APP.set_config(body)
                return self._send(200, {"ok": True, "config": APP.config if changed else None})
            if self.path == "/api/new-person":
                return self._send(200, new_person(len(APP.config.get("people", [])) + 1))
            if self.path == "/api/source-volume":
                src = (APP.config.get("source") or {}).get("id")
                if not src:
                    return self._send(400, {"error": "No sound source picked"})
                if "volume" in body:
                    devvol.set_volume(src, body["volume"])
                if "mute" in body:
                    devvol.set_mute(src, body["mute"])
                return self._send(200, devvol.get(src))
            if self.path == "/api/test-mic":
                return self._send(200, APP.engine.test_mic(body.get("id"), 5.0))
            if self.path == "/api/refresh-devices":
                APP.refresh_devices()
                return self._send(200, APP.devices)
            if self.path == "/api/closing":
                APP.closing_at = time.time()
                return self._send(200, {"ok": True})
            if self.path == "/api/sound-settings":
                os.startfile("ms-settings:sound")
                return self._send(200, {"ok": True})
            if self.path == "/api/update/check":
                return self._send(200, {"update": APP.check_update(), "error": APP.update_error})
            if self.path == "/api/update/apply":
                info = APP.update_info or APP.check_update()
                if not info or not info.get("newer"):
                    return self._send(200, {"ok": False, "error": "You're on the latest version"})
                updater.apply(info["url"])
                threading.Timer(0.5, shutdown).start()
                return self._send(200, {"ok": True})
            if self.path == "/api/quit":
                threading.Timer(0.3, shutdown).start()
                return self._send(200, {"ok": True})
        except Exception as e:
            log(traceback.format_exc())
            return self._send(500, {"error": str(e)})
        self._send(404, {"error": "not found"})


SERVER = None


def shutdown():
    log("shutting down")
    try:
        APP.restore_route()
        APP.engine.shutdown()
    finally:
        os._exit(0)


def open_window():
    edge = None
    for p in (r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
              r"C:\Program Files\Microsoft\Edge\Application\msedge.exe"):
        if os.path.exists(p):
            edge = p
    edge = edge or shutil.which("msedge")
    if edge:
        subprocess.Popen([edge, f"--app={URL}", "--window-size=1120,780"])
    else:
        webbrowser.open(URL)


def already_running():
    try:
        with urllib.request.urlopen(URL + "api/hello", timeout=0.7) as r:
            return json.load(r).get("app") == APP_NAME
    except Exception:
        return False


def background():
    last_dev = 0
    APP.check_update()
    while True:
        time.sleep(1)
        now = time.time()
        if now - last_dev > 4:
            if APP.refresh_devices():
                APP.apply()
            last_dev = now
        if int(now) % 2 == 0:
            APP.route_tick()  # something switched Windows' output away: take it back
        APP.engine.expire_tests()
        # window closed (and not just reloaded): stop
        if APP.closing_at and now - APP.closing_at > 4 and APP.last_request <= APP.closing_at + 0.5:
            shutdown()


def main():
    global APP, SERVER
    if already_running():
        open_window()
        return
    log(f"{APP_NAME} {VERSION} starting")
    APP = App()
    SERVER = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    threading.Thread(target=background, daemon=True).start()
    if "--no-window" not in sys.argv:
        open_window()
    SERVER.serve_forever()


if __name__ == "__main__":
    main()
