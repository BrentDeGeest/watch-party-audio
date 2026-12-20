"""Audio engine: copies what the laptop plays to many output devices,
each with its own volume, delay and voice boost, and mixes in microphones
so people can talk to each other.

How the sound flows:
  source device (loopback) --> SourceThread --> one "media" ring per listener
  each mic --> MicThread (noise gate) --> one "voice" ring per listener who has Listen on
  OutputThread per listener: reads its rings, applies settings, plays on its device

Every device runs on its own clock, so each OutputThread nudges its playback
speed by a tiny amount (well under 1%) to keep its buffer at the target size.
That keeps a 3-hour movie in sync without crackles.
"""

import functools
import math
import re
import threading
import time
import warnings

from rescue import is_virtual  # first: it also sets numpy to one thread
import numpy as np
import soundcard as sc
import soundfix  # noqa: F401  (repairs soundcard)
from soundcard.mediafoundation import _ffi

import appaudio
import echo
import phoneaudio

warnings.filterwarnings("ignore", module="soundcard")

SR = 48000          # sample rate for everything
BLOCK = 480         # 10 ms per processing block
MAX_DELAY_MS = 600

def is_handsfree(name):
    # Bluetooth headsets in "phone call mode" show up with this in their name.
    return "hands-free" in name.lower() or "handsfree" in name.lower()


def bt_base(name):
    """'Hoofdtelefoon (soundcore Sport X20 Hands-Free AG Audio)' -> 'soundcore sport x20'.
    Lets us match a Bluetooth headset's stereo output, call output and mic."""
    m = re.search(r"\(([^()]*)\)\s*$", name or "")
    inner = (m.group(1) if m else name or "").strip()
    inner = re.sub(r"^\d+-\s*", "", inner)
    inner = re.sub(r"\s+(stereo|hands-?free( ag audio)?)$", "", inner, flags=re.I)
    return inner.strip().lower()


VIRTUAL_PREFERENCE = ("voicemeeter input", "cable input", "steam streaming speakers")


def pick_virtual(speakers):
    """The silent virtual device Windows plays into while the app routes the sound."""
    for pref in VIRTUAL_PREFERENCE:
        for s in speakers:
            if pref in s["name"].lower():
                return s
    return None


# A virtual cable: what plays into its speaker side comes out of its mic side.
# Other programs (Discord) can then pick that mic. (speaker name, mic name)
CALL_CABLES = (("steam streaming microphone", "steam streaming microphone"),
               ("cable input", "cable output"))


def pick_call_cable(speakers, mics):
    """The cable that carries everyone's mics into a call, or None."""
    taken = pick_virtual(speakers)
    for spk_hint, mic_hint in CALL_CABLES:
        for s in speakers:
            if spk_hint in s["name"].lower() and not (taken and taken["id"] == s["id"]):
                for m in mics:
                    if mic_hint in m.name.lower():
                        return {"id": s["id"], "name": s["name"], "mic": {"id": m.id, "name": m.name}}
    return None


def list_devices():
    speakers = []
    for s in sc.all_speakers():
        speakers.append({"id": s.id, "name": s.name,
                         "virtual": is_virtual(s.name), "handsfree": is_handsfree(s.name)})
    mics = []
    all_mics = sc.all_microphones()
    for m in all_mics:
        if is_virtual(m.name):
            continue
        mics.append({"id": m.id, "name": m.name, "handsfree": is_handsfree(m.name)})
    try:
        default = sc.default_speaker().id
    except Exception:
        default = None
    return {"speakers": speakers, "mics": mics, "default_speaker": default,
            "call_cable": pick_call_cable(speakers, all_mics)}


def _find(devices, dev_id, dev_name):
    for d in devices:
        if d.id == dev_id:
            return d
    if dev_name:  # ids can change after re-pairing; fall back to the name
        for d in devices:
            if d.name == dev_name:
                return d
    return None


class Ring:
    """Thread-safe FIFO of audio frames."""

    def __init__(self, seconds=3.0, channels=2):
        self.cap = int(SR * seconds)
        self.buf = np.zeros((self.cap, channels), np.float32)
        self.r = 0
        self.n = 0
        self.lock = threading.Lock()

    def write(self, d):
        with self.lock:
            m = len(d)
            if m >= self.cap:
                d, m = d[-self.cap:], self.cap
            over = self.n + m - self.cap
            if over > 0:  # full: forget the oldest audio
                self.r = (self.r + over) % self.cap
                self.n -= over
            w = (self.r + self.n) % self.cap
            k = min(m, self.cap - w)
            self.buf[w:w + k] = d[:k]
            if k < m:
                self.buf[:m - k] = d[k:]
            self.n += m

    def read(self, m):
        out = np.zeros((m, self.buf.shape[1]), np.float32)
        with self.lock:
            k = min(m, self.n)
            a = min(k, self.cap - self.r)
            out[:a] = self.buf[self.r:self.r + a]
            if a < k:
                out[a:k] = self.buf[:k - a]
            self.r = (self.r + k) % self.cap
            self.n -= k
        return out, k

    def available(self):
        return self.n

    def drop(self, m):
        with self.lock:
            m = min(m, self.n)
            self.r = (self.r + m) % self.cap
            self.n -= m

    def pad_front(self, m):
        """Insert silence before the next frame to be read (adds delay now)."""
        with self.lock:
            m = min(m, self.cap - self.n)
            self.r = (self.r - m) % self.cap
            end = self.r + m
            if end <= self.cap:
                self.buf[self.r:end] = 0
            else:
                self.buf[self.r:] = 0
                self.buf[:end - self.cap] = 0
            self.n += m

    def clear(self):
        with self.lock:
            self.r = 0
            self.n = 0


def _highpass(f0):
    w0 = 2 * math.pi * f0 / SR
    c, alpha = math.cos(w0), math.sin(w0) / math.sqrt(2)
    return [(1 + c) / 2, -(1 + c), (1 + c) / 2], [1 + alpha, -2 * c, 1 - alpha]


def _peaking(f0, gain_db, q):
    a = 10 ** (gain_db / 40)
    w0 = 2 * math.pi * f0 / SR
    alpha = math.sin(w0) / (2 * q)
    return ([1 + alpha * a, -2 * math.cos(w0), 1 - alpha * a],
            [1 + alpha / a, -2 * math.cos(w0), 1 - alpha / a])


class BlockFilter:
    """Runs filter steps over a 10 ms block with a few matrix multiplications, instead of
    sample by sample: as quick as scipy's filter, without loading all of scipy for it."""

    def __init__(self, *steps):
        self.steps = [([b / den[0] for b in num], [a / den[0] for a in den]) for num, den in steps]
        n, m = BLOCK // 4, 2 * len(steps)  # in four parts: that's the quickest
        # what one click does: to the sound, and to the filter's memory after each sample
        out, mem = self._run([1.0] + [0.0] * (n - 1), [0.0] * m)
        row = np.arange(n)[:, None] - np.arange(n)
        self.sound = np.where(row >= 0, np.array(out)[np.maximum(row, 0)], 0.0)
        self.sound_to_mem = np.array(mem)[::-1].T.copy()
        # what each bit of memory still does when no sound comes in
        rest = [self._run([0.0] * n, [float(i == k) for i in range(m)]) for k in range(m)]
        self.mem_to_sound = np.array([r[0] for r in rest]).T.copy()
        self.mem = np.array([r[1][-1] for r in rest]).T.copy()

    def _run(self, x, z):
        out, mem = [], []
        for v in x:
            for i, (b, a) in enumerate(self.steps):
                y = b[0] * v + z[2 * i]
                z[2 * i] = b[1] * v - a[1] * y + z[2 * i + 1]
                z[2 * i + 1] = b[2] * v - a[2] * y
                v = y
            out.append(v)
            mem.append(list(z))
        return out, mem

    def start(self, channels=2):
        return np.zeros((len(self.mem), channels))

    def __call__(self, x, z):
        out = np.empty(x.shape)
        n = len(self.sound)
        for i in range(0, len(x), n):
            part = x[i:i + n].astype(np.float64)
            out[i:i + n] = self.sound @ part + self.mem_to_sound @ z
            z = self.sound_to_mem @ part + self.mem @ z
        return out, z


# Voice boost EQ: cut rumble below 120 Hz, lift the speech range around 2.5 kHz.
VOICE_EQ = BlockFilter(_highpass(120), _peaking(2500, 5.0, 0.9))


class Worker(threading.Thread):
    def __init__(self, engine, name):
        super().__init__(daemon=True, name=name)
        self.engine = engine
        self.stop_flag = threading.Event()
        self.status = "starting"
        self.beat = time.time()  # last time sound went through

    def stuck(self):
        """Says it works, but nothing has moved for a while (happens after sleep or a driver hiccup),
        or the device never finished opening."""
        return time.time() - self.beat > {"ok": 8, "starting": 25}.get(self.status, 1e9)

    def stop(self):
        self.stop_flag.set()


class SourceThread(Worker):
    """Records what's playing on the source device and hands it to every listener."""

    def __init__(self, engine, dev_id, dev_name):
        super().__init__(engine, "source")
        self.dev_id, self.dev_name = dev_id, dev_name
        self.level = 0.0
        self.tap = None  # callcheck.py puts a list here to listen along for a moment

    def run(self):
        while not self.stop_flag.is_set():
            try:
                spk = _find(sc.all_speakers(), self.dev_id, self.dev_name)
                if spk is None:
                    self.status = "source device not found"
                    time.sleep(2)
                    continue
                mic = sc.get_microphone(spk.id, include_loopback=True)
                with mic.recorder(samplerate=SR, channels=2, blocksize=BLOCK) as rec:
                    self.beat, self.status = time.time(), "ok"
                    while not self.stop_flag.is_set():
                        d = rec.record(numframes=BLOCK).astype(np.float32, copy=False)
                        self.beat = time.time()
                        if d.ndim == 1:
                            d = np.stack([d, d], 1)
                        elif d.shape[1] == 1:
                            d = np.repeat(d, 2, 1)
                        elif d.shape[1] > 2:
                            d = d[:, :2]
                        self.level = max(float(np.abs(d).max()) if len(d) else 0.0, self.level * 0.9)
                        tap = self.tap
                        if tap is not None:
                            tap.append(d.copy())
                        self.engine.echo_reference(d, "source")
                        outs = [o for o in self.engine.output_list() if o.pid != "call"]  # no movie in the call
                        blocks = self.engine.read_app_blocks() if any(o.app_mode for o in outs) else None
                        # A recording fails: better the normal sound than a missing app. But that has
                        # every program in it, so whoever may not hear one waits a bit longer for a fix.
                        raw, raw_all = self.engine.apps_failing(2), self.engine.apps_failing(10)
                        for out in outs:
                            if out.app_mode and blocks is not None and not (raw_all if out.excluded else raw):
                                out.media.write(out.app_mix(blocks))
                            else:
                                out.media.write(d)
            except Exception as e:  # device unplugged, driver hiccup...
                self.status = f"error: {e}"
                time.sleep(2)


class EchoReference:
    """What the room speakers play, handed to one mic's echo filter in step with that mic.

    The filter can only learn an echo that stays equally late, so the timing must be
    steady: corrections for clock drift are tiny and slow (unlike for playback)."""

    FILL = int(0.03 * SR)

    def __init__(self):
        self.ring = Ring(1.0, channels=1)
        self.fill = None
        self.frac = 0.0
        self.owed = 0  # samples that came too late: skip them, so the timing doesn't shift

    def read(self):
        if self.owed:
            k = min(self.owed, self.ring.available())
            self.ring.drop(k)
            self.owed -= k
        avail = self.ring.available() - self.owed
        if self.fill is None:
            if avail < self.FILL:
                return np.zeros(BLOCK, np.float32)
            self.fill = avail
        self.fill = 0.998 * self.fill + 0.002 * avail
        err = self.fill - self.FILL
        if abs(avail - self.FILL) > 0.25 * SR:  # the speakers stopped or restarted: start over
            self.ring.clear()
            self.fill, self.owed, self.frac = None, 0, 0.0
            return np.zeros(BLOCK, np.float32)
        exact = BLOCK * (1.0 + max(-0.0003, min(0.0003, err / SR * 0.01))) + self.frac
        need = int(round(exact))
        self.frac = exact - need
        raw, got = self.ring.read(need)
        self.owed += need - got
        raw = raw[:, 0]
        if need == BLOCK:
            return raw
        return np.interp(np.linspace(0, need - 1, BLOCK), np.arange(need), raw).astype(np.float32)


class MicThread(Worker):
    """Records one person's mic, gates out silence and sends it to listeners."""

    def __init__(self, engine, pid, dev_id, dev_name):
        super().__init__(engine, f"mic-{pid}")
        self.pid = pid
        self.dev_id, self.dev_name = dev_id, dev_name
        self.level_db = -90.0
        self.talking = False
        self.ref = None      # EchoReference while the echo filter is on
        self.filter = None

    def _clean(self, mono):
        """Echo filter, when this person has it on."""
        level = self.engine.person(self.pid).get("echo")
        if level not in echo.LEVELS:
            self.ref = self.filter = None
            return mono
        if self.filter is None:
            self.filter, self.ref = echo.EchoFilter(level), EchoReference()
        if self.filter.level != level:
            self.filter.set_level(level)
        return self.filter.process(mono, self.ref.read())

    def run(self):
        hold = 0.0
        gain = 0.0
        while not self.stop_flag.is_set():
            try:
                phone = phoneaudio.is_phone(self.dev_id)
                mic = phoneaudio.microphone(self.dev_id) if phone else _find(sc.all_microphones(), self.dev_id, self.dev_name)
                if mic is None:
                    self.status = "mic not found"
                    time.sleep(0.3 if phone else 2)
                    continue
                with mic.recorder(samplerate=SR, channels=1, blocksize=BLOCK) as rec:
                    self.beat, self.status = time.time(), "ok"
                    while not self.stop_flag.is_set():
                        d = rec.record(numframes=BLOCK).astype(np.float32, copy=False)
                        self.beat = time.time()
                        mono = d.mean(axis=1) if d.ndim == 2 else d
                        if len(mono) == BLOCK:
                            mono = self._clean(mono)
                        rms = float(np.sqrt(np.mean(mono ** 2))) if len(mono) else 0.0
                        db = 20 * math.log10(rms + 1e-9)
                        # Mic volume comes after the gate, so a lower volume never cuts your words off
                        vol = (float(self.engine.person(self.pid).get("mic_vol", 100)) / 100) ** 2
                        self.level_db = db + 20 * math.log10(vol + 1e-9)
                        if db > self.engine.settings().get("gate_db", -45):
                            hold = 0.35  # keep the gate open a moment after you stop talking
                        else:
                            hold -= len(mono) / SR
                        self.talking = hold > 0
                        target = 1.0 if self.talking else 0.0
                        ramp = np.linspace(gain, gain + (target - gain) * 0.5, len(mono), dtype=np.float32)
                        gain = float(ramp[-1]) if len(ramp) else gain
                        if gain < 0.001 and target == 0:
                            continue
                        st = np.repeat((mono * ramp * vol)[:, None], 2, 1)
                        if self.engine.person(self.pid).get("mic_on"):
                            for out in self.engine.output_list():
                                if out.pid != self.pid and out.hears_voice(self.pid):
                                    out.voice_ring(self.pid).write(st)
                        if self.engine.testing(self.pid):  # Test mic: hear yourself
                            own = self.engine.outputs.get(self.pid)
                            if own:
                                own.voice_ring(self.pid).write(st)
            except Exception as e:
                self.status = f"error: {e}"
                self.talking = False
                time.sleep(2)


def _taps(hits):
    """Little UI sounds, like fingertips on wood: list of (when, pitch, ring, loudness, knock).
    ring: how long it rings (seconds); knock: how much of the dull 'tk' of the touch itself."""
    total = max(at + ring * 7 for at, _, ring, _, _ in hits) + 0.03
    y = np.zeros(int(SR * total))
    rng = np.random.default_rng(7)  # always the same sound
    for at, f, ring, vol, knock in hits:
        n = int(SR * ring * 7)
        t = np.arange(n) / SR
        glide = t + 0.12 * 0.006 * (1 - np.exp(-t / 0.006))  # starts a touch higher, like a real tap
        tap = np.sin(2 * np.pi * f * glide) * np.exp(-t / ring)
        tap += 0.22 * np.sin(2 * np.pi * 2.76 * f * t) * np.exp(-t / (ring * 0.3))  # a wooden bar's overtone
        tap += knock * np.convolve(rng.standard_normal(n), np.hanning(17) / 3, "same") * np.exp(-t / 0.0035)
        tap *= 0.5 - 0.5 * np.cos(np.pi * np.minimum(t / 0.002, 1))  # no hard edge at the start
        tap *= np.minimum((n - 1 - np.arange(n)) / (0.004 * SR), 1)  # nor at the end
        a = int(SR * at)
        y[a:a + n] += tap * vol
    spec = np.fft.rfft(y)  # round off the highs
    hz = np.fft.rfftfreq(len(y), 1 / SR)
    y = np.fft.irfft(spec / np.sqrt(1 + (hz / 3200) ** 4), len(y)).astype(np.float32)
    return np.stack([y, y], 1)


FX = {
    "on": _taps([(0, 392, 0.030, 0.07, 0.3), (0.075, 587, 0.042, 0.08, 0.25)]),
    "off": _taps([(0, 587, 0.028, 0.06, 0.25), (0.075, 392, 0.040, 0.075, 0.3)]),
    "soft_on": _taps([(0, 523, 0.026, 0.06, 0.35)]),
    "soft_off": _taps([(0, 392, 0.026, 0.06, 0.35)]),
    "pick": _taps([(0, 330, 0.018, 0.05, 0.4), (0.05, 494, 0.022, 0.045, 0.2)]),
    "drop": _taps([(0, 165, 0.034, 0.11, 0.5), (0.085, 247, 0.018, 0.035, 0.3), (0.135, 247, 0.014, 0.016, 0.3)]),
    "chime": _taps([(0, 392, 0.09, 0.05, 0.15), (0.11, 523, 0.10, 0.05, 0.12), (0.22, 784, 0.13, 0.045, 0.1)]),
    # a card folding out or in: light ticks for the rows, then one soft thock
    "unfold": _taps([(i * 0.034, f, 0.010, 0.026 + i * 0.002, 0.9) for i, f in enumerate([392, 440, 523, 587, 659, 784, 880])]
                    + [(0.30, 262, 0.032, 0.085, 0.45)]),
    "fold": _taps([(i * 0.026, f, 0.010, 0.034 - i * 0.002, 0.9) for i, f in enumerate([784, 659, 587, 523, 440])]
                  + [(0.17, 196, 0.034, 0.10, 0.5)]),
}


class AppCaptureThread(Worker):
    """Records one program's sound on its own. Usually that's one main process
    (helpers included); a program that runs twice gets one recording each."""

    def __init__(self, engine, key, pids):
        super().__init__(engine, f"app-{key}")
        self.key, self.pids = key, list(pids)
        self.rings = {pid: Ring(1.0) for pid in self.pids}
        self.primed = set()
        self.stats = {"under": 0, "drop": 0, "reads": 0, "retries": 0}
        self.bad_since = time.time()  # None while every recording works

    def failing(self, seconds):
        """Broken for a while: people should get the normal sound instead."""
        return self.bad_since is not None and time.time() - self.bad_since > seconds

    def run(self):
        recs, retry_at = {}, 0
        if not self.pids:  # all its sound is in another program's recording (Steam and its game): nothing to wait for
            self.status, self.bad_since = "ok", None
        try:
            while not self.stop_flag.is_set():
                if len(recs) < len(self.pids) and time.time() >= retry_at:
                    for pid in self.pids:
                        if pid not in recs:
                            try:
                                recs[pid] = appaudio.ProcessRecorder(pid)
                            except Exception as e:
                                self.status = f"error: {e}"
                                self.stats["retries"] += 1
                                print(f"recording {self.key} ({pid}) failed, trying again: {e}", flush=True)
                    retry_at = time.time() + 1.5
                    if len(recs) == len(self.pids):
                        self.status, self.bad_since = "ok", None
                for pid, r in list(recs.items()):
                    try:
                        x = r.read()
                    except Exception as e:
                        self.status = f"error: {e}"
                        self.bad_since = self.bad_since or time.time()
                        r.close()
                        del recs[pid]
                        continue
                    if x is not None and len(x):
                        self.rings[pid].write(x)
                time.sleep(0.004)
        finally:
            for r in recs.values():
                r.close()

    def take(self):
        """One block, or None while it's filling up."""
        mix = None
        for pid, ring in self.rings.items():
            avail = ring.available()
            if avail > 0.12 * SR:  # got ahead: catch up
                self.stats["drop"] += 1
                ring.drop(avail - int(0.03 * SR))
                avail = ring.available()
            if pid not in self.primed:
                if avail < 3 * BLOCK:  # 30 ms cushion: app sound arrives in uneven bursts
                    continue
                self.primed.add(pid)
            d, got = ring.read(BLOCK)
            if got < BLOCK:
                self.stats["under"] += 1
                self.primed.discard(pid)
            mix = d if mix is None else mix + d
        self.stats["reads"] += 1
        return mix


def app_gain(p, key, places):
    """How loud this person hears a program. places: program -> who hears it, for the
    programs that have their own spot (the Programs card); the rest follow the cards."""
    a = (p.get("apps") or {}).get(key) or {}
    if key in places:
        if p.get("id") not in places[key]:
            return 0.0
    elif a.get("on") is False:
        return 0.0
    return (float(a.get("vol", 100)) / 100) ** 2


def wants_app_mix(p, keys, places):
    """True when this person hears some program differently than the plain device sound."""
    return any(app_gain(p, k, places) != 1 for k in keys)


def play_block(player, block):
    """player.play(), without the bug in soundcard: that one hands over ALL the free room in
    the device's buffer, even when the block is shorter, so the rest plays as a gap. Devices
    that ask for 20 ms at a time (HS80) got a 10 ms hole every time and sounded robotic."""
    if isinstance(player, phoneaudio.PhoneSpeaker):
        return player.write(block)
    data = np.ascontiguousarray(block, dtype=np.float32)
    while len(data):
        n = min(player._render_available_frames(), len(data))
        if n <= 0:
            time.sleep(0.001)
            continue
        raw = data[:n].tobytes()
        buf = player._render_buffer(n)
        _ffi.memmove(buf[0], raw, len(raw))
        player._render_release(n)
        data = data[n:]


class OutputThread(Worker):
    """Plays the mix for one person on their device."""

    blocksize = BLOCK

    def __init__(self, engine, pid, dev_id, dev_name):
        super().__init__(engine, f"out-{pid}")
        self.pid = pid
        self.dev_id, self.dev_name = dev_id, dev_name
        self.media = Ring(3.0)
        self.voices = {}
        self.voices_lock = threading.Lock()
        self.primed = {}
        self.level = 0.0
        self.base_ms = 30.0      # safety buffer: small, grows by itself if the device stutters
        self.voice_ms = 30.0     # same for voices: what's waiting before someone's sentence starts playing
        self.voice_gaps = []
        self.calm_since = time.time()  # last hiccup: a grown reserve shrinks again after a quiet minute
        self.underruns = []
        self.fill = None
        self.opened_at = time.time()
        self.frac = 0.0
        self.eq_state = VOICE_EQ.start()
        self.comp_db = 0.0
        self.duck = 1.0
        self.app_mode = False
        self.excluded = frozenset()  # programs that play somewhere else
        self.fx = Ring(2.0)
        self.was_ok = False

    def app_mix(self, blocks):
        p, places = self.person(), self.engine.places
        mix = np.zeros((BLOCK, 2), np.float32)
        for key, b in blocks.items():
            g = app_gain(p, key, places)
            if g and b is not None:
                mix += b * g
        return mix

    def person(self):
        return self.engine.person(self.pid)

    def hears_voice(self, mic_pid):
        """'Listen to': everyone ("all") or a list of chosen people."""
        hv = self.person().get("hear_voices", "all")
        return hv == "all" or mic_pid in (hv or [])

    def voice_ring(self, mic_pid):
        with self.voices_lock:
            ring = self.voices.get(mic_pid)
            if ring is None:
                ring = self.voices[mic_pid] = Ring(1.0)
            return ring

    def run(self):
        while not self.stop_flag.is_set():
            try:
                phone = phoneaudio.is_phone(self.dev_id)
                spk = phoneaudio.speaker(self.dev_id) if phone else _find(sc.all_speakers(), self.dev_id, self.dev_name)
                if spk is None:
                    self.status = "device not connected"
                    time.sleep(0.3 if phone else 2)
                    continue
                with spk.player(samplerate=SR, channels=2, blocksize=self.blocksize) as player:
                    self.beat, self.status = time.time(), "ok"
                    if not self.was_ok:  # headset (re)connected: little chime in it
                        self.was_ok = True
                        self.engine.play_fx(self.pid, "chime")
                    self.media.clear()
                    self.fill = None
                    self.opened_at = time.time()
                    while not self.stop_flag.is_set():
                        block = self._next_block()
                        if self.pid == "room":
                            self.engine.echo_reference(block, "room")
                        play_block(player, block)
                        self.beat = time.time()
            except Exception as e:
                self.status = f"error: {e}"
                self.was_ok = False
                time.sleep(2)

    def _take_media(self, delay_ms):
        target = (self.base_ms + delay_ms) / 1000 * SR
        avail = self.media.available()
        self.fill = avail if self.fill is None else 0.98 * self.fill + 0.02 * avail
        err = self.fill - target
        if abs(err) > 0.06 * SR:  # big change (start, delay slider moved): jump straight there
            if err > 0:
                self.media.drop(int(err))
            else:
                self.media.pad_front(int(-err))
            self.fill = target
            err = 0.0
        # small drift: play up to 0.8% faster/slower until the buffer is back on target
        ratio = 1.0 + max(-0.008, min(0.008, err / SR * 0.25))
        exact = BLOCK * ratio + self.frac
        need = int(round(exact))
        self.frac = exact - need
        raw, got = self.media.read(need)
        if got < need and time.time() - self.opened_at > 3:  # ignore start-up hiccups
            now = time.time()
            self.calm_since = now
            self.underruns = [t for t in self.underruns if now - t < 20] + [now]
            if len(self.underruns) >= 2 and self.base_ms < 160:
                self.base_ms += 10
                self.underruns = []
        if need == BLOCK:
            return raw
        x_old = np.arange(need)
        x_new = np.linspace(0, need - 1, BLOCK)
        return np.stack([np.interp(x_new, x_old, raw[:, c]) for c in range(2)], 1).astype(np.float32)

    def _take_voices(self):
        mix = np.zeros((BLOCK, 2), np.float32)
        with self.voices_lock:
            rings = list(self.voices.items())
        for mic_pid, ring in rings:
            avail = ring.available()
            if avail > 0.15 * SR:  # mic got ahead: catch up
                ring.drop(avail - int(0.04 * SR))
                avail = ring.available()
            if not self.primed.get(mic_pid):
                if avail >= self.voice_ms / 1000 * SR:
                    self.primed[mic_pid] = True
                else:
                    continue
            d, got = ring.read(BLOCK)
            if got < BLOCK:
                self.primed[mic_pid] = False
                mic = self.engine.mics.get(mic_pid)
                if mic and mic.talking:  # ran dry in the middle of a sentence, not at its end
                    now = time.time()
                    self.calm_since = now
                    self.voice_gaps = [t for t in self.voice_gaps if now - t < 20] + [now]
                    if len(self.voice_gaps) >= 2 and self.voice_ms < 80:
                        self.voice_ms += 10
                        self.voice_gaps = []
            mix += d * (float((self.person().get("hear_vol") or {}).get(mic_pid, 100)) / 100) ** 2
        return mix

    def _voice_boost(self, x):
        mid = (x[:, 0] + x[:, 1]) * 0.5
        side = (x[:, 0] - x[:, 1]) * 0.5 * 0.55  # dialogue lives in the middle
        x = np.stack([mid + side, mid - side], 1)
        x, self.eq_state = VOICE_EQ(x, self.eq_state)
        # compressor: quiet parts up, explosions down
        rms = float(np.sqrt(np.mean(x ** 2))) + 1e-9
        lvl = 20 * math.log10(rms)
        over = lvl + 28
        target = (-over * (1 - 1 / 3) if over > 0 else 0.0) + 6
        coef = 0.5 if target < self.comp_db else 0.03
        new = self.comp_db + (target - self.comp_db) * coef
        g = 10 ** (np.linspace(self.comp_db, new, len(x), dtype=np.float32) / 20)
        self.comp_db = new
        return (x * g[:, None]).astype(np.float32)

    def _next_block(self):
        p = self.person()
        st = self.engine.settings()
        if time.time() - self.calm_since > 60:
            self.base_ms = max(30.0, self.base_ms - 10)
            self.voice_ms = max(30.0, self.voice_ms - 10)
            self.calm_since = time.time()
        media = self._take_media(float(p.get("delay", 0)))  # always read, so timing stays right
        if not p.get("hear_media", True):
            media = np.zeros_like(media)
        elif p.get("boost"):
            media = self._voice_boost(media)
        else:
            self.comp_db = 0.0
        voices = self._take_voices()
        vol = (float(p.get("volume", 70)) / 100) ** 2
        talking = float(np.abs(voices).max()) > 0.003
        duck_target = 0.35 if (talking and st.get("duck", True)) else 1.0
        self.duck += (duck_target - self.duck) * (0.3 if duck_target < self.duck else 0.05)
        dev = (float(p.get("media_vol", 100)) / 100) ** 2
        # Volume is the person's master: device sound and voices both follow it
        out = (media * (dev * self.duck) + voices * (float(st.get("voice_volume", 100)) / 100) ** 2 * 1.5) * vol
        if p.get("mute"):
            out[:] = 0
        if self.fx.available():  # UI sounds: always heard, even when muted
            fx, _ = self.fx.read(BLOCK)
            out = out + fx
        peak = float(np.abs(out).max())
        if peak > 0.95:
            out = np.tanh(out)
        self.level = max(min(peak, 1.0), self.level * 0.85)
        return out.astype(np.float32)


class CallThread(OutputThread):
    """Plays everyone's mics (and nothing else) into the virtual cable that
    Discord uses as its microphone."""

    blocksize = 2 * BLOCK   # a call has time for a bit more safety than a movie
    cable_gain = 0.0   # silent until main.py measured it: undoes the cable's own boost (Steam's adds 30 dB)

    def _next_block(self):
        out = self._take_voices() * 1.5
        peak = float(np.abs(out).max())
        if peak > 0.9:
            out = np.tanh(out)
            peak = float(np.abs(out).max())
        self.level = max(min(peak, 1.0), self.level * 0.85)
        return (out * self.cable_gain).astype(np.float32)


def locked(method):
    """The whole method counts as one change, so it can't bring back older settings."""
    @functools.wraps(method)
    def run(self, *a):
        with self.lock:
            return method(self, *a)
    return run


class Engine:
    def __init__(self):
        self.lock = threading.RLock()
        self.closed = False
        self.replaced = []  # when stuck sound threads were swapped
        self.cfg = {"running": False, "people": [], "settings": {}}
        self.source = None
        self.outputs = {}
        self.mics = {}
        self.tests = {}  # person id -> time their Test mic ends
        self.apps = {}  # programs playing on the source: key -> {"name", "pids", "active"}
        self.app_captures = {}
        self.places = {}  # program -> ids that hear it, for programs with their own spot
        self.call_cable = None  # {"id", "name", "mic"}: where the Discord mic mix goes
        self.devices = []  # speaker list from list_devices(), kept fresh by main.py

    # --- read access for the worker threads -------------------------------
    def person(self, pid):
        if pid == "room":
            return self._room()
        if pid == "call":
            return {"id": "call", "output": self.call_cable, "mic": None,
                    "hear_voices": (self.cfg.get("call") or {}).get("people", "all")}
        for p in self.cfg.get("people", []):
            if p.get("id") == pid:
                return p
        return {}

    def _room(self):
        """Room speakers (TV) as an output, when the app routes the sound itself."""
        r = self.cfg.get("room") or {}
        return {"id": "room", "output": r.get("output"), "volume": r.get("volume", 100),
                "delay": r.get("delay", 0), "mute": r.get("mute", False), "boost": r.get("boost", False),
                "hear_media": True, "hear_voices": [], "mic": None}

    def _all_people(self, cfg):
        people = {p["id"]: p for p in cfg.get("people", []) if p.get("id") and not p.get("off")}
        if cfg.get("auto_route") and (cfg.get("room") or {}).get("output"):
            people["room"] = self._room()
        if (cfg.get("call") or {}).get("on") and self.call_cable:
            people["call"] = {"id": "call", "output": self.call_cable, "mic": None}
        return people

    def _effective_output(self, p):
        """Normally the person's own pick. With a Bluetooth Hands-Free mic open, that
        headset's stereo output goes silent, so play through its call channel instead."""
        out = p.get("output") or {}
        mic = p.get("mic") or {}
        if out.get("id") and is_handsfree(mic.get("name") or "") and (p.get("mic_on") or self.testing(p.get("id"))):
            base = bt_base(out.get("name"))
            if base and base == bt_base(mic.get("name")):
                for s in self.devices:
                    if s.get("handsfree") and bt_base(s["name"]) == base:
                        return {"id": s["id"], "name": s["name"], "callmode": True}
        return out

    def echo_reference(self, block, origin):
        """The room sound, for mics with the echo filter on: what the app sends to the
        room speakers, or the source device itself when that is what plays in the room."""
        if origin == ("room" if "room" in self.outputs else "source"):
            for m in list(self.mics.values()):
                ref = m.ref
                if ref:
                    ref.ring.write(block.mean(axis=1, keepdims=True))

    def settings(self):
        return self.cfg.get("settings", {})

    def output_list(self):
        return list(self.outputs.values())

    # --- apply a new config from the UI ------------------------------------
    def apply(self, cfg):
        with self.lock:
            if self.closed:
                return
            self.cfg = cfg
            running = bool(cfg.get("running"))
            src = cfg.get("source") or {}
            src_id = src.get("id")

            # source
            want_src = running and src_id
            if self.source and (not want_src or self.source.dev_id != src_id):
                self.source.stop()
                self.source = None
            if want_src and not self.source:
                self.source = SourceThread(self, src_id, src.get("name"))
                self.source.start()

            people = self._all_people(cfg)

            # outputs (never play to the source device: that would loop forever)
            for pid in list(self.outputs):
                o = self.outputs[pid]
                p = people.get(pid)
                out = self._effective_output(p) if p else {}
                if not running or not p or out.get("id") != o.dev_id or out.get("id") == src_id:
                    o.stop()
                    del self.outputs[pid]
            for pid, p in people.items():
                out = self._effective_output(p)
                if running and out.get("id") and out.get("id") != src_id and pid not in self.outputs:
                    o = (CallThread if pid == "call" else OutputThread)(self, pid, out["id"], out.get("name"))
                    o.callmode = bool(out.get("callmode"))
                    self.outputs[pid] = o
                    o.start()

            # mics
            for pid in list(self.mics):
                m = self.mics[pid]
                p = people.get(pid)
                mic = (p or {}).get("mic") or {}
                if not running or not p or not self._wants_mic(p) or mic.get("id") != m.dev_id:
                    m.stop()
                    del self.mics[pid]
            for pid, p in people.items():
                mic = p.get("mic") or {}
                if running and self._wants_mic(p) and pid not in self.mics:
                    m = MicThread(self, pid, mic["id"], mic.get("name"))
                    self.mics[pid] = m
                    m.start()

            self._update_apps(running, people)

    def play_fx(self, pid, kind):
        """A little UI sound in one person's own headphones (never the TV)."""
        if not self.settings().get("ui_sounds", True) or kind not in FX or pid in ("room", "call"):
            return
        o = self.outputs.get(pid)
        if o and not o.fx.available():
            o.fx.write(FX[kind])

    # --- sound per app -------------------------------------------------------
    @locked
    def set_apps(self, apps):
        """Called every couple of seconds with the programs that play on the source."""
        if apps is None:  # Windows didn't answer: keep what we know
            return
        if {k: sorted(v["pids"]) for k, v in apps.items()} != {k: sorted(v["pids"]) for k, v in self.apps.items()}:
            self.apps = apps
            if self.cfg:
                self.apply(self.cfg)
        else:
            self.apps = apps
            if self.cfg.get("programs") and self._places(self._all_people(self.cfg)) != self.places:
                self.apply(self.cfg)  # a headset came or went

    def read_app_blocks(self):
        return {k: c.take() for k, c in list(self.app_captures.items())}

    def apps_failing(self, seconds):
        return any(c.failing(seconds) for c in list(self.app_captures.values()))

    def _places(self, people):
        """Who hears each program that has its own spot. Spots that can't play right now (card off,
        headset gone) don't count; with none left the program plays the normal way, never nowhere."""
        out = {}
        if self.cfg.get("auto_route"):
            for key, prog in (self.cfg.get("programs") or {}).items():
                to = frozenset(pid for pid in prog.get("to") or [] if pid in people and pid in self.outputs
                               and self.outputs[pid].status in ("ok", "starting") and people[pid].get("hear_media", True))
                if to:
                    out[key] = to
        return out

    def _update_apps(self, running, people):
        keys = set(self.apps)
        self.places = places = self._places(people)
        people = {pid: p for pid, p in people.items() if pid != "call"}  # the call only gets voices
        needed = running and appaudio.supported() and any(wants_app_mix(p, keys, places) for p in people.values())
        for key in list(self.app_captures):
            c = self.app_captures[key]
            a = self.apps.get(key)
            if not needed or not a or sorted(a["pids"]) != sorted(c.pids):
                c.stop()
                del self.app_captures[key]
        if needed:
            for key, a in self.apps.items():
                if key not in self.app_captures:
                    c = AppCaptureThread(self, key, a["pids"])
                    self.app_captures[key] = c
                    c.start()
        for pid, o in self.outputs.items():
            p = people.get(pid)
            excluded = frozenset(k for k, to in places.items() if k in keys and pid not in to)
            o.app_mode = bool(needed and p and wants_app_mix(p, keys, places))
            if excluded - o.excluded and o.app_mode:
                o.media.clear()  # with a delay set, they'd still hear it for a moment
            o.excluded = excluded

    def _wants_mic(self, p):
        """Open the mic when it's on or being tested, and while muted too so its
        level shows. Not Bluetooth Hands-Free mics while muted: opening those
        drops the headphones to phone-call quality."""
        mic = p.get("mic") or {}
        if not mic.get("id"):
            return False
        return bool(p.get("mic_on")) or self.testing(p["id"]) or not is_handsfree(mic.get("name") or "")

    def testing(self, pid):
        return time.time() < self.tests.get(pid, 0)

    @locked
    def test_mic(self, pid, seconds):
        p = self.person(pid)
        if not p:
            return {"ok": False, "error": "Unknown person"}
        if p.get("off"):
            return {"ok": False, "error": "Turn this card on first"}
        if not (p.get("mic") or {}).get("id"):
            return {"ok": False, "error": "Pick a mic first"}
        if not (p.get("output") or {}).get("id"):
            return {"ok": False, "error": "Pick where you hear first"}
        if not self.cfg.get("running"):
            return {"ok": False, "error": "Press Stopped to start the app first"}
        self.tests[pid] = time.time() + seconds
        self.apply(self.cfg)
        return {"ok": True, "seconds": seconds}

    @locked
    def expire_tests(self):
        done = [pid for pid, t in self.tests.items() if time.time() >= t]
        for pid in done:
            del self.tests[pid]
        if done:
            self.apply(self.cfg)

    def status(self):
        st = {"source": None, "people": {}, "apps_supported": appaudio.supported(),
              "apps": {k: {"name": v["name"], "active": v["active"], "mixer": v.get("mixer")} for k, v in self.apps.items()},
              "places": {k: sorted(v) for k, v in self.places.items()},
              "app_recording": {k: c.status for k, c in list(self.app_captures.items())}}
        if self.source:
            st["source"] = {"status": self.source.status, "level": round(self.source.level, 3)}
        for p in list(self.cfg.get("people", [])) + [{"id": "room"}]:
            pid = p.get("id")
            o = self.outputs.get(pid)
            m = self.mics.get(pid)
            st["people"][pid] = {
                "callmode": bool(o and getattr(o, "callmode", False)),
                "output": o.status if o else None,
                "level": round(o.level, 3) if o else 0,
                "buffer_ms": round(o.base_ms) if o else None,
                "mic": m.status if m else None,
                "mic_db": round(m.level_db, 1) if m else None,
                "talking": bool(m and m.talking),
                "testing": self.testing(pid),
            }
        c = self.outputs.get("call")
        st["call"] = {"output": c.status if c else None, "level": round(c.level, 3) if c else 0}
        return st

    def _drop_all(self):
        with self.lock:
            threads = ([self.source] if self.source else []) + [*self.outputs.values(), *self.mics.values(), *self.app_captures.values()]
            self.source = None
            self.outputs, self.mics, self.app_captures = {}, {}, {}
        for t in threads:
            t.stop()

    def restart(self):
        """Opens every device again, keeping all settings."""
        with self.lock:
            self._drop_all()
            time.sleep(0.3)
            self.apply(self.cfg)

    def replace_stuck(self):
        """Swaps sound threads that stand still for new ones. Returns their names."""
        with self.lock:
            names = []
            if self.source and self.source.stuck():
                self.source.stop()
                names.append(self.source.name)
                self.source = None
            for group in (self.outputs, self.mics):
                for pid in [k for k, t in group.items() if t.stuck()]:
                    names.append(group[pid].name)
                    group.pop(pid).stop()
            if names:
                now = time.time()
                self.replaced = [t for t in self.replaced if now - t < 600] + [now]
                self.apply(self.cfg)
        return names

    def works(self):
        """Is the sound really coming in and going out somewhere?"""
        outs = [o for k, o in list(self.outputs.items()) if k != "call"]
        return bool(self.source and self.source.status == "ok" and any(o.status == "ok" for o in outs))

    def shutdown(self):
        with self.lock:
            self.apply({"running": False, "people": [], "settings": {}})
            self.closed = True
