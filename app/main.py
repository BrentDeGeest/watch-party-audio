"""Watch Party Audio: starts the audio engine and the control panel window.

The panel is a small local web page (only reachable from this laptop)
opened in an Edge app window. Closing the window stops the app.
"""

import copy
import ctypes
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
import appaudio  # noqa: E402
import callcheck  # noqa: E402
import remote  # noqa: E402
import updater  # noqa: E402
from version import APP_NAME, VERSION  # noqa: E402

PORT = int(os.environ.get("WPA_PORT", "8790"))
REMOTE_PORT = PORT + 5  # phone remotes, only while they're on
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
        p.setdefault("mic_vol", 100)     # how loud this person's mic is, for everyone and the call
        p.setdefault("echo", "off")      # echo filter: off, light, strong
        p.setdefault("media_vol", 100)   # how loud the device sound is, for this person
        p.setdefault("hear_vol", {})     # person id -> how loud that voice is, for this person
        p.setdefault("off", False)       # card switched off: no sound, no mic, settings kept
        p.setdefault("small", False)     # card folded to its small version
        p.setdefault("guest", False)     # shown in the Guests section
        p.setdefault("apps", {})         # app key -> {"on", "vol"}, for this person
    cfg.setdefault("settings", {}).setdefault("ui_sounds", True)
    cfg["settings"].setdefault("keys_target", "room")  # volume keys: room speakers
    cfg["settings"].setdefault("remotes", False)       # phone remotes on the home network
    cfg.setdefault("call", {"on": False, "people": "all"})  # everyone's mics as one mic for Discord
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
        self.devices = {"speakers": [], "mics": [], "default_speaker": None, "call_cable": None}
        self.mic_muted = {}  # person id -> True when the mic is muted on the headset / in Windows
        self.callcheck = callcheck.CallCheck(self.engine)
        self.route_lock = threading.RLock()
        self.cfg_lock = threading.RLock()
        self.rev = int(time.time() * 1000)  # goes up with every change, so panel and phones notice each other's
        self.route = self.load_route()
        self.refresh_devices()
        self.config = self.load_config()
        self.update_info = None
        self.update_error = None
        self.route_error = None
        self.last_request = time.time()
        self.closing_at = None
        self.remote = remote.Remote(self, REMOTE_PORT, DATA_DIR)
        self.fill_room()
        self.route_tick()
        self.apply()
        self.remote.update(self.config["settings"].get("remotes"))

    def person(self, pid):
        return next((p for p in self.config.get("people", []) if p["id"] == pid), None)

    def refresh_devices(self):
        try:
            devices = eng.list_devices()
        except Exception as e:
            log("device list failed:", e)
            return False
        changed = [s["id"] for s in devices["speakers"]] != [s["id"] for s in self.devices["speakers"]]
        changed = changed or devices["call_cable"] != self.devices["call_cable"]
        self.devices = devices
        self.engine.devices = devices["speakers"]
        self.engine.call_cable = devices["call_cable"]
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

    def check_mics(self):
        """Headsets mute their own mic (a flipped-up arm, a button): Windows knows, so show it.
        Also reads how much the Discord cable boosts, so the app can undo it."""
        self.mic_muted = {p["id"]: bool(devvol.get(p["mic"]["id"]).get("mute"))
                          for p in self.config.get("people", []) if (p.get("mic") or {}).get("id")}
        call, cable = self.engine.outputs.get("call"), self.devices.get("call_cable")
        if call and cable:
            db = devvol.gain_db(cable["mic"]["id"])
            call.cable_gain = 10 ** (-max(-20.0, min(30.0, db or 0.0)) / 20)

    # --- volume keys -----------------------------------------------------------
    # With automatic routing, volume keys (and headsets like the HS80 whose wheel
    # sends volume keys) change the silent virtual device. The app turns that
    # into the chosen person's own volume, then puts the virtual device back at 50%.

    keys_event = None
    keys_armed = None

    def volume_keys(self):
        with self.cfg_lock:
            self._volume_keys()

    def _volume_keys(self):
        target = self.config.get("settings", {}).get("keys_target")
        if not target or not self.auto_active() or (self.person(target) or {}).get("off"):
            self.keys_armed = None
            return
        v = self.virtual()
        st = devvol.get(v["id"])
        if "error" in st:
            return
        if self.keys_armed != (v["id"], target):  # start from the middle, so both keys work
            try:
                devvol.set_volume(v["id"], 50)
                devvol.set_mute(v["id"], False)
                self.keys_armed = (v["id"], target)
            except Exception:
                pass
            return
        if target == "room":
            p = self.config.setdefault("room", {})
            p.setdefault("id", "room")
        else:
            p = next((x for x in self.config.get("people", []) if x["id"] == target), None)
        if not p:
            return
        changed = False
        if st["volume"] != 50:
            p["volume"] = max(0, min(150, int(p.get("volume", 70)) + round((st["volume"] - 50) * 1.5)))
            changed = True
        if st["mute"]:
            p["mute"] = not p.get("mute")
            changed = True
        if changed:
            try:
                devvol.set_volume(v["id"], 50)
                devvol.set_mute(v["id"], False)
            except Exception:
                pass
            seq = (self.keys_event or {}).get("seq", 0) + 1
            self.keys_event = {"seq": seq, "id": p["id"], "volume": p["volume"], "mute": bool(p.get("mute"))}
            self.rev += 1
            self.save_config()
            self.apply()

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

    def patch(self, change):
        """Apply small changes from the panel or a phone, so they never overwrite each other:
        {"set": [[path, value], ...], "add": [person, ...], "remove": [id, ...], "order": [id, ...]}
        A path is like ["settings", "duck"] or ["people", id, "volume"]."""
        with self.cfg_lock:
            cfg = copy.deepcopy(self.config)  # the sound threads keep reading the old one meanwhile
            gone = set(change.get("remove") or [])
            cfg["people"] = [p for p in cfg["people"] if p["id"] not in gone]
            known = {p["id"] for p in cfg["people"]}
            cfg["people"] += [p for p in change.get("add") or [] if p["id"] not in known]
            order = {pid: i for i, pid in enumerate(change.get("order") or [])}
            if order:
                cfg["people"].sort(key=lambda p: order.get(p["id"], len(order)))
            for path, value in change.get("set") or []:
                path = [str(x) for x in path]
                node = cfg
                if path[0] == "people":
                    node = next((p for p in cfg["people"] if p["id"] == path[1]), None)
                    if node is None:
                        continue  # someone just removed that person
                    path = path[2:]
                for key in path[:-1]:
                    if not isinstance(node.get(key), dict):
                        node[key] = {}
                    node = node[key]
                if value is None and path[-1] in ("apps", "hear_vol"):
                    value = {}
                node[path[-1]] = value
            self.config = migrate(cfg)
            self.fill_room()
            self.rev += 1
            self.save_config()
            self.route_tick()
            self.apply()
            if gone:
                self.remote.forget_removed({p["id"] for p in cfg["people"]})
            self.remote.update(self.config["settings"].get("remotes"))
            return self.rev

    def state(self):
        auto = self.auto_active()
        src = (self.config.get("source") or {}).get("id")
        v = self.virtual()
        return {"app": APP_NAME, "version": VERSION, "rev": self.rev, "remote": self.remote.status(), "config": self.config, "devices": self.devices,
                "status": self.engine.status(),
                "auto": {"active": auto, "virtual": v, "error": self.route_error},
                "effective_source": self.effective().get("source"),
                "source_volume": devvol.get(src) if (src and not auto) else None,
                "keys_event": self.keys_event,
                "mic_muted": self.mic_muted,
                "callcheck": self.callcheck.status(),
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
        if self.path == "/theme.css":
            return self._file("theme.css", "text/css; charset=utf-8")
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
            if self.path == "/api/patch":
                APP.closing_at = None
                return self._send(200, {"ok": True, "rev": APP.patch(body)})
            if self.path == "/api/remote":
                if not APP.person(body.get("id")):
                    return self._send(400, {"error": "Unknown person"})
                return self._send(200, APP.remote.link(body["id"], bool(body.get("fresh"))))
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
            if self.path == "/api/fx":
                APP.engine.play_fx(body.get("id"), body.get("kind"))
                return self._send(200, {"ok": True})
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


def panel_windows():
    """Panel windows that are already open (left over after an update, or a second start). Only Edge/Chrome app windows with exactly our title."""
    user32 = ctypes.windll.user32
    proto = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)
    found = []

    def check(hwnd, _):
        title, cls = ctypes.create_unicode_buffer(200), ctypes.create_unicode_buffer(100)
        user32.GetWindowTextW(ctypes.c_void_p(hwnd), title, 200)
        user32.GetClassNameW(ctypes.c_void_p(hwnd), cls, 100)
        if title.value == APP_NAME and cls.value == "Chrome_WidgetWin_1" and user32.IsWindowVisible(ctypes.c_void_p(hwnd)):
            found.append(hwnd)
        return True

    try:
        user32.EnumWindows(proto(check), None)
    except Exception as e:
        log("couldn't look for open windows:", e)
    return found


def open_window(running=False):
    """Shows the panel, and keeps it to one window."""
    user32 = ctypes.windll.user32
    old = panel_windows()
    if old and running:  # the app is already open: bring its window to the front
        user32.ShowWindow(ctypes.c_void_p(old[0]), 9)
        user32.SetForegroundWindow(ctypes.c_void_p(old[0]))
        return
    for hwnd in old:  # the window of the version that just stopped
        user32.PostMessageW(ctypes.c_void_p(hwnd), 0x0010, None, None)  # WM_CLOSE, like clicking the X
    if old:
        time.sleep(0.5)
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
    last_dev, started = 0, time.time()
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
            APP.engine.set_apps(appaudio.list_apps((APP.effective().get("source") or {}).get("id")))
        APP.check_mics()
        APP.volume_keys()
        APP.engine.expire_tests()
        # window closed (and not just reloaded): stop
        # (not right after starting: that's the old version's window closing)
        if APP.closing_at and now - started > 20 and now - APP.closing_at > 4 and APP.last_request <= APP.closing_at + 0.5:
            shutdown()


def main():
    global APP, SERVER
    if already_running():
        open_window(running=True)
        return
    log(f"{APP_NAME} {VERSION} starting")
    APP = App()
    SERVER = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    threading.Thread(target=background, daemon=True).start()
    APP.callcheck.start()
    if "--no-window" not in sys.argv:
        open_window()
    SERVER.serve_forever()


if __name__ == "__main__":
    main()
