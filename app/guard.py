"""Watches over the app from a tiny process of its own.

When the app crashes or freezes, this gives Windows its speakers back straight away and
starts the app again. After 3 crashes in 10 minutes it stops trying and leaves the sound
on the normal speakers. Closing the app the normal way ends this too.

  guard.py <pid>       watch that app
  guard.py --sign-in   after signing in to Windows: the laptop went off while the app ran
"""

import ctypes
import http.client
import os
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import rescue  # noqa: E402

PORT = int(os.environ.get("WPA_PORT", "8790"))
DATA_DIR = os.path.join(os.environ.get("APPDATA") or HERE, "WatchPartyAudio")
CRASHES = os.path.join(DATA_DIR, "crashes.json")
QUIET = bool(os.environ.get("WPA_QUIET"))
MAX_CRASHES, WITHIN = 3, 600
FREEZE = 6            # checks without an answer, 5 to 10 s each
FROZEN_CODE = 70
# Ended on purpose: Task Manager or a script (1, -1), or Windows signing out
ON_PURPOSE = (1, 0xFFFFFFFF, 0x40010004, 0xC000013A)

k32 = ctypes.windll.kernel32
k32.OpenProcess.restype = ctypes.c_void_p


def log(*a):
    try:
        with open(os.path.join(DATA_DIR, "log.txt"), "a", encoding="utf-8") as f:
            print(time.strftime("%d-%m %H:%M:%S"), "guard:", *a, file=f)
    except OSError:
        pass


def alive(timeout=2.5):
    try:
        c = http.client.HTTPConnection("127.0.0.1", PORT, timeout=timeout)
        c.request("GET", "/api/alive")
        ok = c.getresponse().read() == b'{"ok": true}'
        c.close()
        return ok  # the app says no itself when its own checks stand still
    except OSError:
        return False
    except http.client.HTTPException:
        return False


def watch(pid):
    """Waits for the app to end. Returns how it ended (0 = closed normally)."""
    h = k32.OpenProcess(0x100000 | 0x1000 | 0x1, False, pid)  # wait, ask exit code, end it
    if not h:
        return None  # already gone
    h = ctypes.c_void_p(h)
    seen, missed, last, rounds = False, 0, time.time(), 0
    while k32.WaitForSingleObject(h, 5_000) == 0x102:  # still running
        slept = time.time() - last > 25
        rounds += 1
        if alive():
            seen, missed = True, 0
        elif slept:
            missed = 0  # the laptop was asleep: give it time to wake up
        elif seen or rounds > 24:  # starting up never takes this long
            missed += 1
            if missed >= FREEZE:
                log("the app doesn't answer any more, ending it")
                k32.TerminateProcess(h, FROZEN_CODE)
                missed = 0
        last = time.time()
    code = ctypes.c_uint32()
    k32.GetExitCodeProcess(h, ctypes.byref(code))
    return code.value


def crashed_too_often():
    now = time.time()
    times = [t for t in rescue.load(CRASHES).get("times", []) if now - t < WITHIN] + [now]
    rescue.save(CRASHES, {"times": times})
    return len(times) >= MAX_CRASHES


def start_again():
    for _ in range(3):
        child = None
        try:
            child = subprocess.Popen([rescue.pythonw(), os.path.join(HERE, "main.py"), "--recovered"]
                             + [a for a in sys.argv[2:] if a == "--no-window"], cwd=HERE, close_fds=True)
        except OSError as e:
            log("couldn't start the app:", e)
        for _ in range(20):
            time.sleep(2)
            if alive(2):
                log("the app runs again")
                return True
            if child is None or child.poll() is not None:
                break  # ended by itself: try again
        else:
            return True  # slow, but still busy starting; its own guard watches it
    return False


def tell(text):
    log(text)
    if not QUIET:
        ctypes.windll.user32.MessageBoxW(None, text, "Watch Party Audio", 0x40 | 0x40000)


def main():
    signing_in = "--sign-in" in sys.argv
    code = 0 if signing_in else watch(int(sys.argv[1]))
    one = rescue.OneCopy()
    if not one.take(0):
        return  # the app already runs again: the sound is its job now
    route = rescue.load(os.path.join(DATA_DIR, "routing.json"))
    name = None
    if route.get("routed"):
        log("sound left on the silent device" if signing_in else f"the app ended (code {code})")
        if signing_in:
            rescue.arm()  # Windows runs this only once: ask again until it worked
        name = rescue.keep_trying(DATA_DIR, log)
    one.release()
    if code == 0 or code in ON_PURPOSE or route.get("closing"):
        return
    where = f"Your sound is back on {name}." if name else "Pick your speakers with the sound icon in the taskbar."
    if crashed_too_often():
        tell(f"Watch Party Audio stopped a few times in a row, so it stays closed for now. {where}")
    elif not start_again():
        tell(f"Watch Party Audio stopped and couldn't start again. {where}")


if __name__ == "__main__":
    main()
