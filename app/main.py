"""Watch Party Audio: starts the audio engine and the control panel window.

The panel is a small local web page (only reachable from this laptop)
opened in an Edge app window. Closing the window stops the app.
"""

import copy
import ctypes
import faulthandler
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
import warnings
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import engine as eng  # noqa: E402
import devvol  # noqa: E402  (after engine: import order matters for Windows COM)
import appaudio  # noqa: E402
import callcheck  # noqa: E402
import phoneaudio  # noqa: E402
import remote  # noqa: E402
import rescue  # noqa: E402
import updater  # noqa: E402
from version import APP_NAME, VERSION  # noqa: E402

PORT = int(os.environ.get("WPA_PORT", "8790"))
REMOTE_PORT = PORT + 5  # phone remotes, only while they're on
URL = f"http://127.0.0.1:{PORT}/"
DATA_DIR = os.path.join(os.environ.get("APPDATA") or HERE, "WatchPartyAudio")
CONFIG_PATH = os.path.join(DATA_DIR, "config.json")
os.makedirs(DATA_DIR, exist_ok=True)

if sys.stdout is None:  # started with pythonw: no console, so log to a file
    LOG_PATH = os.path.join(DATA_DIR, "log.txt")
    try:
        if os.path.getsize(LOG_PATH) > 1_000_000:
            os.replace(LOG_PATH, LOG_PATH + ".old")
    except OSError:
        pass
    sys.stdout = sys.stderr = open(LOG_PATH, "a", encoding="utf-8", buffering=1)
try:
    faulthandler.enable(sys.stderr)  # a hard crash leaves a trace of where it happened
except Exception:
    pass
warnings.filterwarnings("ignore", module="pycaw")  # complains about every device, hides real problems


def log(*a):
    print(time.strftime("%d-%m %H:%M:%S"), *a, flush=True)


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
    # program -> {"name", "to": ["room" or person ids]}: programs with their own spot; empty = follows the cards
    if not cfg.get("discord_split"):  # Discord became two programs: its pings start with the settings of the call
        for apps in [p["apps"] for p in cfg.get("people", [])] + [cfg.get("programs") or {}]:
            if "discord" in apps:
                apps.setdefault(appaudio.DISCORD_SOUNDS, copy.deepcopy(apps["discord"]))
        for key, name in (("discord", "Discord calls"), (appaudio.DISCORD_SOUNDS, "Discord sounds")):
            if key in (cfg.get("programs") or {}):
                cfg["programs"][key]["name"] = name
        cfg["discord_split"] = True
    here = {p["id"] for p in cfg.get("people", []) if p.get("id")} | {"room"}
    cfg["programs"] = {k: {"name": v.get("name") or k, "to": [x for x in v.get("to") or [] if x in here]}
                       for k, v in (cfg.get("programs") or {}).items() if isinstance(v, dict)}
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
        if self.route.pop("closing", None):
            self.save_route()
        self.closing = False
        self.armed = False  # the sign-in check is set
        self.broken_since, self.broken_until = None, 0
        self.beat = time.time()  # the background checks still run
        self.guard = None
        self.refresh_devices()
        self.config = self.load_config()
        self.update_info = None
        self.update_error = None
        self.route_error = None
        self.last_request = time.time()
        self.closing_at = None
        self.recovered = time.strftime("%H:%M") if "--recovered" in sys.argv else None
        self.discord_listens = False
        self.win_volumes = {}
        self.low_memory = False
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
        return rescue.load(ROUTE_PATH)

    def save_route(self):
        rescue.save(ROUTE_PATH, self.route)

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
            spare = self.room_spare()
            if spare:
                cfg["room"] = dict(cfg.get("room") or {}, output=spare)
        return cfg

    def room_spare(self):
        """The room speakers aren't connected (TV off or unplugged): other speakers to use until
        they're back. None while all is well. Never someone's headset."""
        room = (self.config.get("room") or {}).get("output") or {}
        if not room.get("id") or any(s["id"] == room["id"] for s in self.devices["speakers"]):
            return None
        used = {(p.get("output") or {}).get("id") for p in self.config.get("people", []) if not p.get("off")}
        s = rescue.pick_real(self.devices["speakers"], avoid=used, headsets=False)
        return {"id": s["id"], "name": s["name"]} if s else None

    def apply(self):
        with self.cfg_lock:  # so an older setting can't arrive after a newer one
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
            if self.closing:
                return
            v = self.virtual()
            # never take the sound when there's nowhere to send it
            want = self.config.get("running") and self.config.get("auto_route") and v and self.destination()
            if not want:
                self.restore_route()
                return
            if not self.armed:  # also when the last copy was killed and left Windows on the silent device
                rescue.arm()
                self.armed = True
            now = devvol.default_outputs()
            cur = next((i for i in now if i and i != v["id"]), v["id"])  # both kinds of sound must come to the app
            if cur == v["id"] and not self.route.get("routed"):
                # already there (after a crash, or the old speakers were gone): still ours to undo
                self.take_route(self.route.get("last") or (self.config.get("room") or {}).get("output") or {})
            if cur and cur != v["id"]:
                name = next((s["name"] for s in self.devices["speakers"] if s["id"] == cur), cur)
                if not self.route.get("routed"):
                    # remember what Windows had before the app took over; later switches
                    # (like Bluetooth headphones connecting) don't replace it
                    self.take_route({"id": cur, "name": name})
                try:
                    devvol.set_default_output(v["id"])
                    self.route_error = None
                    log(f"Windows output: {name} -> {v['name']} (app routes the sound)")
                except Exception as e:
                    self.route_error = f"Couldn't switch Windows' output: {e}"
                    log(self.route_error)

    def close_soon(self):
        """Closed on purpose: nothing may take the sound again, and the guard must not restart us."""
        with self.route_lock:
            if not self.closing:
                self.closing = True
                self.route["closing"] = True
                self.save_route()

    def check_works(self):
        """Devices can be listed and still refuse to play (after sleep, a driver problem).
        Then Windows gets its speakers back, and the app tries again a minute later."""
        now = time.time()
        if not self.route.get("routed") or self.engine.works():
            self.broken_since = None
            return
        self.broken_since = self.broken_since or now
        if now - self.broken_since > 25:
            log("no device wants to play, giving the sound back for a minute")
            self.broken_since, self.broken_until = None, now + 60
            self.route_tick()

    def destination(self):
        """Is there any connected device the app would play on?"""
        if time.time() < self.broken_until:
            return False  # everything is connected but refuses to play: leave the sound to Windows for now
        here = {s["id"] for s in self.devices["speakers"] if not rescue.is_virtual(s["name"])}
        out = [(self.effective().get("room") or {}).get("output")]
        out += [p.get("output") for p in self.config.get("people", []) if not p.get("off")]
        return any((o or {}).get("id") in here or phoneaudio.listening((o or {}).get("id")) for o in out)

    def take_route(self, restore):
        self.route = {"routed": True, "restore": restore}
        self.save_route()

    def set_mixer(self, key, volume):
        """A program's slider in the Windows volume mixer, moved from the panel or a phone."""
        src, vol, a = (self.effective().get("source") or {}).get("id"), max(0, min(100, int(volume))), self.engine.apps.get(key)
        if not src or a is None:
            raise KeyError("unknown program")
        if not appaudio.set_mixer(src, key, vol):
            raise LookupError("Windows doesn't list that program right now")
        a["mixer"] = vol  # shows right away; the next look at Windows confirms it

    def check_discord(self):
        """Is Discord recording the app's own mic right now?"""
        cable = self.devices.get("call_cable")
        self.discord_listens = bool(cable and ((appaudio.list_apps(cable["mic"]["id"]) or {}).get("discord") or {}).get("active"))

    def alerts(self):
        """Things that make people wonder why there's no sound, in plain words, with the fix."""
        out, cfg = [], self.config
        people = [p for p in cfg.get("people", []) if not p.get("off")]
        if self.recovered:
            out.append({"id": "recovered", "kind": "info",
                        "text": f"The app stopped unexpectedly at {self.recovered} and started itself again. Your sound is back."})
        if not cfg.get("running"):
            return out
        spare, room = (self.room_spare() if self.auto_active() else None), cfg.get("room") or {}
        if spare:
            out.append({"id": "spare:" + spare["id"], "kind": "info",
                        "text": f"{room['output']['name']} isn't connected, so the room sound plays on {spare['name']}. It moves back by itself."})
        if self.auto_active() and not self.destination():
            out.append({"id": "nobody", "kind": "warn",
                        "text": "The app has nowhere to play: no speakers or headsets that work are connected and switched on. Until then Windows plays the normal way."})
        if self.auto_active():
            names = {s["id"]: s["name"] for s in self.devices["speakers"]}
            for d, vol in self.win_volumes.items():
                mine = [p for p in self.players() if self.device_of(p) == d]
                if d not in names or not mine:
                    continue
                if vol is not None and vol < 50 and any(not p.get("mute") and int(p.get("volume", 70)) >= 100 for p in mine):
                    out.append({"id": "low:" + d, "kind": "warn", "do": "turn_up", "arg": d, "button": "Set to 70%",
                                "text": f"Too quiet? Windows keeps {names[d]} at {vol}%, and the taskbar slider can't change that while the app runs."})
                who = [p.get("name", "?") for p in mine if p is not self.config.get("room")]
                if who and len(mine) > len(who) and not mine[0].get("mute"):
                    out.append({"id": "double:" + d, "kind": "info",
                                "text": f"{who[0]}'s card and the room both play on {names[d]}, so you hear everything twice. Switch one of them off or mute it."})
        if self.discord_listens:
            call = cfg.get("call") or {}
            who = call.get("people", "all")
            if not call.get("on"):
                out.append({"id": "call-off", "kind": "warn", "do": "call", "button": "Turn on Discord mic",
                            "text": "Discord uses this app as its microphone, but Discord mic is off. Nobody in the call can hear you."})
            elif not any(p.get("mic") and p.get("mic_on") and not self.mic_muted.get(p["id"])
                         and (who == "all" or p["id"] in who) for p in people):
                out.append({"id": "call-silent", "kind": "warn",
                            "text": "Discord mic is on, but nobody in the call has a working mic. Check that their card and mic are on, and that the headset isn't muted."})
        if self.low_memory:
            out.append({"id": "memory", "kind": "warn",
                        "text": "This laptop is almost out of memory, so sound can stutter or stop. Closing some browser tabs or big programs helps."})
        return out

    def check_mics(self):
        """Headsets mute their own mic (a flipped-up arm, a button): Windows knows, so show it.
        Also reads how much the Discord cable boosts, so the app can undo it."""
        self.mic_muted = {p["id"]: bool(devvol.get(p["mic"]["id"]).get("mute"))
                          for p in self.config.get("people", []) if (p.get("mic") or {}).get("id") and not phoneaudio.is_phone(p["mic"]["id"])}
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

    def players(self):
        """Everything that plays sound now: the room speakers and the cards that are on."""
        return [self.config.get("room") or {}] + [p for p in self.config.get("people", []) if not p.get("off")]

    def device_of(self, p):
        out = p.get("output") or {}
        if p is self.config.get("room"):
            out = self.room_spare() or out
        return out.get("id")

    def turn_up(self, dev_id):
        """The "Turn up" button: Windows' own volume of a speaker or headset the app plays on."""
        if any(self.device_of(p) == dev_id for p in self.players()):
            devvol.set_volume(dev_id, 70)
            self.win_volumes[dev_id] = 70

    def check_volumes(self):
        """Windows' own volume per device in use. Its slider in the taskbar moves the silent
        device while the app runs, so a low one stays low without anyone seeing why."""
        here = {s["id"] for s in self.devices["speakers"]}
        self.win_volumes = {d: devvol.get(d).get("volume") for d in {self.device_of(p) for p in self.players()} if d in here}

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
        # others on the very same speakers go along: else the keys seem to do nothing
        both = [p] + [x for x in self.players() if x is not p and self.device_of(x) and self.device_of(x) == self.device_of(p)]
        if st["volume"] != 50:
            for x in both:
                x["volume"] = max(0, min(150, int(x.get("volume", 70)) + round((st["volume"] - 50) * 1.5)))
            changed = True
        if st["mute"]:
            mute = not p.get("mute")
            for x in both:
                x["mute"] = mute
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
            try:
                log("Windows output restored to", rescue.give_back(DATA_DIR))
            except Exception as e:
                log("couldn't restore Windows output:", e)  # stays marked, so the guard or the next start does it
            self.route = self.load_route()
            self.armed = False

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
                "alerts": self.alerts(),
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
        if self.path == "/api/alive":  # the guard asking: doesn't count as an open window
            return self._send(200, {"ok": time.time() - APP.beat < 45})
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
            if self.path == "/api/mixer":
                try:
                    APP.set_mixer(str(body.get("key")), body.get("volume", 100))
                except KeyError:
                    return self._send(400, {"error": "unknown program"})
                except LookupError as e:
                    return self._send(409, {"error": str(e)})
                return self._send(200, {"ok": True})
            if self.path == "/api/turn-up":
                APP.turn_up(body.get("id"))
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
                APP.close_soon()
                threading.Timer(0.3, shutdown).start()
                return self._send(200, {"ok": True})
        except Exception as e:
            log(traceback.format_exc())
            return self._send(500, {"error": str(e)})
        self._send(404, {"error": "not found"})


class PanelServer(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):
        if not isinstance(sys.exc_info()[1], ConnectionError):  # a closed window is not a problem
            log(traceback.format_exc())


SERVER = None


def shutdown():
    log("shutting down")
    stuck = threading.Timer(10, os._exit, (0,))  # the guard gives the sound back if this hangs
    stuck.daemon = True
    stuck.start()
    try:
        APP.close_soon()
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


class MEMORYSTATUSEX(ctypes.Structure):
    _fields_ = [("size", ctypes.c_uint32), ("load", ctypes.c_uint32)] + [
        (n, ctypes.c_uint64) for n in ("phys", "phys_free", "commit", "commit_free", "virt", "virt_free", "ext")]


def memory_left():
    """GB programs can still ask Windows for (memory and swap file)."""
    m = MEMORYSTATUSEX(size=ctypes.sizeof(MEMORYSTATUSEX))
    ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(m))
    return m.commit_free / 2**30


def start_guard():
    try:
        return subprocess.Popen([rescue.pythonw(), os.path.join(HERE, "guard.py"), str(os.getpid())]
                         + [a for a in sys.argv if a == "--no-window"], cwd=DATA_DIR, close_fds=True,
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError as e:
        log("couldn't start the guard:", e)


def background():
    started = last = time.time()
    guard_at = started
    try:
        APP.check_update()
    except Exception:
        log(traceback.format_exc())
    tick = {"dev": 0.0}
    while True:
        time.sleep(1)
        now = time.time()
        try:
            if now - last > 20:  # the laptop slept: old sound streams often stay silent after that
                log(f"woke up after {now - last:.0f} s, starting the sound again")
                APP.refresh_devices()
                APP.apply()
                APP.engine.restart()
            last = APP.beat = time.time()
            if now - guard_at > 30 and (APP.guard is None or APP.guard.poll() is not None):
                guard_at = now
                APP.guard = start_guard()  # someone has to watch over us
            background_step(now, started, tick)
        except Exception:  # one bad moment must never end this loop
            log(traceback.format_exc())


def background_step(now, started, tick):
    if now - tick["dev"] > 4:
        if APP.refresh_devices():
            APP.apply()
        tick["dev"] = now
        APP.check_volumes()
        left = memory_left()
        APP.low_memory = left < (2.0 if APP.low_memory else 1.2)
    # every second, so a slider moved in the Windows volume mixer shows up in the panel quickly
    APP.engine.set_apps(appaudio.list_apps((APP.effective().get("source") or {}).get("id"), set(APP.engine.places)))
    if int(now) % 2 == 0:
        APP.route_tick()  # something switched Windows' output away: take it back
        APP.check_works()
        APP.check_discord()
    stuck = APP.engine.replace_stuck()
    if stuck:
        log("sound stood still, started again:", ", ".join(stuck))
        if len(APP.engine.replaced) > 6:
            log("that keeps happening: starting the whole app again")
            os._exit(71)  # the guard does the rest
    APP.check_mics()
    APP.remote.give_back()
    APP.volume_keys()
    APP.engine.expire_tests()
    # window closed (and not just reloaded): stop
    # (not right after starting: that's the old version's window closing)
    if APP.closing_at and now - started > 20 and now - APP.closing_at > 4 and APP.last_request <= APP.closing_at + 0.5:
        shutdown()


def main():
    global APP, SERVER
    one = rescue.OneCopy()
    for _ in range(40):
        if already_running():
            open_window(running=True)
            return
        if one.take(500):  # waits while an older copy or its guard finishes
            break
    else:
        log("another copy is stuck, not starting")
        return
    log(f"{APP_NAME} {VERSION} starting")
    SERVER = PanelServer(("127.0.0.1", PORT), Handler)  # before touching the sound: this can fail
    guard = start_guard()
    APP = App()
    APP.guard = guard
    threading.Thread(target=background, daemon=True).start()
    APP.callcheck.start()
    if "--no-window" not in sys.argv and not (APP.recovered and panel_windows()):  # after a crash the old window still works
        open_window()
    SERVER.serve_forever()


if __name__ == "__main__":
    try:
        main()
    except Exception:
        log(traceback.format_exc())
        os._exit(3)
