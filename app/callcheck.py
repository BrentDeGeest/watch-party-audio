"""Finds out whether Discord's sound reaches this app.

Discord can be set to play straight to one headset. The app then never gets the
call, so nobody else hears it. Windows lists Discord on several devices at once,
so instead of trusting that list this compares the sound itself: what Discord
makes against what the app records. Nothing is stored; it only lives in memory
for a few seconds.
"""

import threading
import time

import numpy as np
import psutil
import soundcard as sc

import appaudio

SR = 48000
STEP = 6          # compare at 8 kHz: plenty for this, and cheap
LOUD = 0.003      # Discord must really be making sound before we judge


def discord_pid(known=None):
    """The main Discord process (the others are its children)."""
    try:  # still the same one? Going through every program is slow
        if known and psutil.Process(known).name().lower().startswith("discord"):
            return known
    except psutil.Error:
        pass
    for p in psutil.process_iter(["name"]):
        try:
            if (p.info["name"] or "").lower() in ("discord.exe", "discordptb.exe", "discordcanary.exe"):
                par = p.parent()
                if par is None or par.name().lower() != p.info["name"].lower():
                    return p.pid
        except Exception:
            pass
    return None


def _mono8k(x):
    x = np.asarray(x, np.float32)
    x = x.mean(axis=1) if x.ndim == 2 else x
    n = len(x) // STEP * STEP
    return x[:n].reshape(-1, STEP).mean(axis=1)


def share(part, whole, max_lag_s=0.4):
    """How much of `part` is inside `whole`: about 1 when it's fully in there,
    about 0 when it isn't, whatever else is playing at the same time."""
    a, b = _mono8k(whole), _mono8k(part)
    n = min(len(a), len(b))
    if n < SR // STEP:
        return None
    a, b = a[:n] - a[:n].mean(), b[:n] - b[:n].mean()
    energy = float(np.dot(b, b))
    if energy <= 1e-9:
        return None
    size = 2 ** int(np.ceil(np.log2(2 * n)))
    c = np.fft.irfft(np.fft.rfft(a, size) * np.conj(np.fft.rfft(b, size)), size)
    lag = int(max_lag_s * SR / STEP)
    return float(np.abs(np.concatenate([c[:lag], c[-lag:]])).max()) / energy


class CallCheck(threading.Thread):
    """Every few seconds: is Discord's sound part of what the app records?"""

    SECONDS = 4.0

    def __init__(self, engine):
        super().__init__(daemon=True, name="callcheck")
        self.engine = engine
        self.running = False     # Discord is open
        self.skips = False       # Discord plays past the app
        self.device = None       # where it plays instead, when found
        self._misses = 0
        self._rec = None
        self._pid = None

    def status(self):
        return {"discord": self.running, "skips": self.skips, "device": self.device}

    def _reset(self):
        self.skips, self.device, self._misses = False, None, 0

    def _close(self):
        if self._rec:
            self._rec.close()
        self._rec = self._pid = None

    def run(self):
        while True:
            try:
                pid = discord_pid(self._pid)
                self.running = pid is not None
                src = self.engine.source
                if pid is None or src is None or src.status != "ok" or not appaudio.supported():
                    self._close()
                    self._reset()
                    time.sleep(4)
                    continue
                if pid != self._pid:
                    self._close()
                    self._rec, self._pid = appaudio.ProcessRecorder(pid), pid
                self._check(src)
            except Exception as e:
                print("discord check:", e, flush=True)
                self._close()
                time.sleep(10)
            time.sleep(2)

    def _collect(self, seconds, ready=None):
        """Discord's own sound for a few seconds."""
        self._rec.read()
        parts, end = [], time.time() + seconds
        if ready:
            ready()
        while time.time() < end:
            d = self._rec.read()
            if d is not None:
                parts.append(d)
            time.sleep(0.01)
        return np.concatenate(parts) if parts else np.zeros((0, 2), np.float32)

    def _check(self, src):
        heard = []
        try:
            d = self._collect(self.SECONDS, lambda: setattr(src, "tap", heard))
        finally:
            src.tap = None
        if not len(d) or not heard or float(np.abs(d).max()) < LOUD:
            return  # nobody is talking: can't tell, keep the last answer
        s = share(d, np.concatenate(heard))
        if s is None:
            return
        if s > 0.45:
            self._reset()
            return
        self._misses += 1
        if self._misses >= 2:
            self.skips = True
            if self.device is None:
                self._locate(src)

    def _locate(self, src):
        """Discord skips the app: which device does it play on?"""
        best = (0.45, None)
        for s in self.engine.devices:
            if s.get("virtual") or s.get("handsfree") or s["id"] == src.dev_id:
                continue
            got = {}

            def rec(dev=s):
                try:
                    with sc.get_microphone(dev["id"], include_loopback=True).recorder(SR, channels=2, blocksize=960) as r:
                        got["x"] = r.record(int(SR * 3))
                except Exception:
                    pass
            t = threading.Thread(target=rec, daemon=True)
            d = self._collect(3.0, t.start)
            t.join(3)
            if "x" not in got or not len(d) or float(np.abs(d).max()) < LOUD:
                continue
            v = share(d, got["x"])
            if v and v > best[0]:
                best = (v, s["name"])
        self.device = best[1]
