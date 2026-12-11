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
    return cfg


def default_config(devices):
    src = None
    for s in devices["speakers"]:
        if s["id"] == devices.get("default_speaker"):
            src = {"id": s["id"], "name": s["name"]}
    return {"running": True, "source": src, "people": [new_person(1)],
            "settings": {"voice_volume": 100, "gate_db": -45, "duck": True}}


class App:
    def __init__(self):
        self.engine = eng.Engine()
        self.devices = {"speakers": [], "mics": [], "default_speaker": None}
        self.refresh_devices()
        self.config = self.load_config()
        self.update_info = None
        self.update_error = None
        self.last_request = time.time()
        self.closing_at = None
        self.engine.apply(self.config)

    def refresh_devices(self):
        try:
            self.devices = eng.list_devices()
        except Exception as e:
            log("device list failed:", e)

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
        self.config = cfg
        self.save_config()
        self.engine.apply(cfg)

    def state(self):
        src = (self.config.get("source") or {}).get("id")
        return {"app": APP_NAME, "version": VERSION, "config": self.config, "devices": self.devices,
                "status": self.engine.status(), "source_volume": devvol.get(src) if src else None,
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
                APP.set_config(body)
                return self._send(200, {"ok": True})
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
            APP.refresh_devices()
            last_dev = now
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
