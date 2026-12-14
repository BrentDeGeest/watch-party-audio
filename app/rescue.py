"""Gives Windows' sound back to real speakers.

While the app runs, Windows plays into a silent virtual device. Whatever way the app
ends, Windows must not stay there, or the laptop is silent. Used by the app when it
closes, and by guard.py when the app couldn't do it itself.
"""

import ctypes
import json
import os
import re
import sys
import time

# numpy reserves ~33 MB per processor thread for big maths, which this app never does
os.environ["OPENBLAS_NUM_THREADS"] = "1"

VIRTUAL_HINTS = ("voicemeeter", "steam streaming", "cable", "virtual")
HEADSET = re.compile(r"head(phone|set)|hoofdtelefoon|oortelefoon|earbud|airpods|buds|hands-?free", re.I)
RUN_ONCE = r"Software\Microsoft\Windows\CurrentVersion\RunOnce"
RUN_NAME = "WatchPartyAudioSound"


def is_virtual(name):
    n = name.lower()
    return any(h in n for h in VIRTUAL_HINTS)


def is_headset(name):
    return bool(HEADSET.search(name))


def pick_real(speakers, wanted=(), avoid=(), headsets=True):
    """The first wanted device that's connected, else the best other real one.
    speakers: [{"id", "name"}]. wanted/avoid: device ids."""
    real = [s for s in speakers if not is_virtual(s["name"])]
    for w in wanted:
        for s in real:
            if w and s["id"] == w:
                return s
    rest = [s for s in real if s["id"] not in avoid and (headsets or not is_headset(s["name"]))]
    rest.sort(key=lambda s: is_headset(s["name"]))  # speakers before headsets
    return rest[0] if rest else None


def load(path):
    try:
        with open(path, encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def save(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f)
    os.replace(tmp, path)


def give_back(data_dir):
    """Puts Windows on real speakers again. Returns the name of what Windows plays on now."""
    import devvol  # here, so the guard stays tiny until it's needed
    import soundcard

    path = os.path.join(data_dir, "routing.json")
    route = load(path)
    speakers = [{"id": s.id, "name": s.name} for s in soundcard.all_speakers()]
    names = {s["id"]: s["name"] for s in speakers}
    now = devvol.default_outputs()
    before = route.get("restore") or route.get("last") or {}
    real = [i for i in now if i in names and not is_virtual(names[i])]
    if len(now) == 1 and real:
        got = {"id": real[0], "name": names[real[0]]}  # already on something real: leave it
    else:
        room = (load(os.path.join(data_dir, "config.json")).get("room") or {}).get("output") or {}
        got = pick_real(speakers, [before.get("id"), room.get("id")])
        if not got:
            raise RuntimeError("no real speakers or headphones connected")
        devvol.set_default_output(got["id"])
        if devvol.default_outputs() != {got["id"]}:
            raise RuntimeError(f"Windows didn't switch to {got['name']}")
    save(path, {"routed": False, "last": before or got, "closing": bool(route.get("closing"))})
    disarm()
    return got["name"]


# --- laptop switched off or crashed while the app ran: fix it at the next sign-in ------

def _real_app():
    return not os.environ.get("WPA_PORT")  # not for test copies


def arm():
    if not _real_app():
        return
    try:
        import winreg
        guard = os.path.join(os.path.dirname(os.path.abspath(__file__)), "guard.py")
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, RUN_ONCE) as k:
            winreg.SetValueEx(k, RUN_NAME, 0, winreg.REG_SZ, f'"{pythonw()}" "{guard}" --sign-in')
    except OSError as e:
        print("couldn't prepare the sign-in check:", e, flush=True)


def disarm():
    if not _real_app():
        return
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_ONCE, 0, winreg.KEY_SET_VALUE) as k:
            winreg.DeleteValue(k, RUN_NAME)
    except OSError:
        pass


class OneCopy:
    """Only one app at a time, and the guard waits its turn: whoever holds this owns the sound."""

    def __init__(self):
        k = ctypes.WinDLL("kernel32")
        k.CreateMutexW.restype = ctypes.c_void_p
        self.k, self.h = k, ctypes.c_void_p(
            k.CreateMutexW(None, False, "Local\\WatchPartyAudio-" + os.environ.get("WPA_PORT", "8790")))

    def take(self, ms):
        return self.k.WaitForSingleObject(self.h, ms) in (0, 0x80)  # ours, or left behind by a crash

    def release(self):
        self.k.ReleaseMutex(self.h)


def pythonw():
    p = os.path.join(os.path.dirname(sys.executable), "pythonw.exe")
    return p if os.path.exists(p) else sys.executable


def keep_trying(data_dir, log, tries=40, pause=3):
    for i in range(tries):
        try:
            name = give_back(data_dir)
            log(f"Windows plays on {name} again")
            return name
        except Exception as e:
            log(f"giving the sound back failed ({i + 1}): {e!r}")
            time.sleep(pause)
    return None
