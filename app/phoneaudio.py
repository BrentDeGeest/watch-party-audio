"""A phone as someone's headphones or microphone.

The phone's page (remote.html) opens one long download with the sound, and sends what its
microphone hears in small pieces. To the engine a phone looks like any other device, with an
id like "phone:<person id>": connected while the page is listening or talking.
"""

import collections
import threading
import time

import numpy as np

SR = 48000
BLOCK = 480
MIC_WAIT = 4 * BLOCK * 2   # 80 ms in reserve: Wi-Fi delivers in bursts
MAX_LISTENERS = 3          # per person


def is_phone(dev_id):
    return bool(dev_id) and str(dev_id).startswith("phone:")


def device(pid, name):
    return {"id": f"phone:{pid}", "name": f"{name}'s phone"}


class Listener:
    """One phone's download: blocks waiting to be sent."""

    def __init__(self):
        self.q = collections.deque()
        self.ready = threading.Condition()
        self.closed = False

    def put(self, data):
        with self.ready:
            self.q.append(data)
            while len(self.q) > 50:  # half a second behind: skip ahead instead of lagging forever
                self.q.popleft()
            self.ready.notify()

    def get(self, timeout=5):
        """Everything that's waiting, at least 20 ms, or None when it's over."""
        with self.ready:
            self.ready.wait_for(lambda: len(self.q) >= 2 or self.closed, timeout)
            if self.closed or not self.q:
                return None
            data = b"".join(self.q)
            self.q.clear()
            return data

    def close(self):
        with self.ready:
            self.closed = True
            self.ready.notify()


class Phone:
    def __init__(self):
        self.lock = threading.Lock()
        self.listeners = []
        self.mic = None  # (session, next piece, {pieces that came too early})
        self.heard = collections.deque()
        self.frames = 0
        self.last = 0.0

    # --- speaker side ---
    def listen(self):
        li = Listener()
        with self.lock:
            self.listeners.append(li)
            extra = self.listeners[:-MAX_LISTENERS]
        for old in extra:
            old.close()
        return li

    def leave(self, li):
        li.close()
        with self.lock:
            if li in self.listeners:
                self.listeners.remove(li)

    def play(self, block):
        data = (np.clip(block, -1, 1) * 32767).astype("<i2").tobytes()
        with self.lock:
            ls = list(self.listeners)
        for li in ls:
            li.put(data)

    # --- microphone side ---
    def hear(self, session, n, raw, rate):
        x = np.frombuffer(raw, "<i2").astype(np.float32) / 32768
        if rate != SR and len(x) > 1:
            x = np.interp(np.linspace(0, len(x) - 1, round(len(x) * SR / rate)), np.arange(len(x)), x).astype(np.float32)
        with self.lock:
            if self.mic and session < self.mic[0] and time.time() - self.last < 3:
                return  # an older page that's still sending: the newest one counts
            if self.mic is None or self.mic[0] != session:
                self.mic = [session, n, {}]
                self.heard.clear()
                self.frames = 0
            _, want, early = self.mic
            if n < want:
                return  # too late, already skipped
            early[n] = x
            if len(early) > 4:  # a piece got lost: go on without it
                want = min(early)
            while want in early:
                piece = early.pop(want)
                self.heard.append(piece)
                self.frames += len(piece)
                want += 1
            self.mic[1] = want
            while self.frames > SR // 2:
                self.frames -= len(self.heard.popleft())
            self.last = time.time()

    def mic_stop(self):
        with self.lock:
            self.mic, self.last, self.frames = None, 0.0, 0
            self.heard.clear()

    def take(self, n):
        out = np.zeros(n, np.float32)
        at = 0
        with self.lock:
            while at < n and self.heard:
                x = self.heard.popleft()
                k = min(len(x), n - at)
                out[at:at + k] = x[:k]
                if k < len(x):
                    self.heard.appendleft(x[k:])
                at += k
            self.frames -= at
        return out


_phones = {}
_lock = threading.Lock()


def phone(dev_id):
    with _lock:
        return _phones.setdefault(str(dev_id).removeprefix("phone:"), Phone())


def listening(dev_id):
    return is_phone(dev_id) and bool(phone(dev_id).listeners)


def talking(dev_id):
    return is_phone(dev_id) and time.time() - phone(dev_id).last < 3


def drop(pid):
    """This person's phone may not listen or talk anymore."""
    p = phone(pid)
    for li in list(p.listeners):
        p.leave(li)
    p.mic_stop()


def drop_all():
    """Phone remotes switched off."""
    for pid in list(_phones):
        drop(pid)


class _Clock:
    """Waits for the next 10 ms, like a sound card would."""

    def __init__(self):
        self.next = time.perf_counter()

    def tick(self):
        self.next += BLOCK / SR
        wait = self.next - time.perf_counter()
        if wait > 0:
            time.sleep(wait)
        elif wait < -0.2:  # the laptop was busy or asleep: don't rush to catch up
            self.next = time.perf_counter()


class PhoneSpeaker:
    """Stands in for a soundcard speaker in OutputThread."""

    def __init__(self, dev_id):
        self.id = dev_id

    def player(self, **_):
        self.phone, self.clock = phone(self.id), _Clock()
        return self

    def __enter__(self):
        return self

    def __exit__(self, *_):
        pass

    def write(self, block):
        if not self.phone.listeners:
            raise RuntimeError("the phone stopped listening")
        self.phone.play(block)
        self.clock.tick()


class PhoneMic:
    """Stands in for a soundcard microphone in MicThread."""

    def __init__(self, dev_id):
        self.id = dev_id

    def recorder(self, **_):
        self.phone, self.clock, self.filling = phone(self.id), _Clock(), True
        return self

    def __enter__(self):
        return self

    def __exit__(self, *_):
        pass

    def record(self, numframes=BLOCK):
        self.clock.tick()
        if not talking(self.id):
            raise RuntimeError("the phone stopped talking")
        have = self.phone.frames
        if self.filling and have < MIC_WAIT:
            return np.zeros((numframes, 1), np.float32)
        self.filling = have < numframes
        if self.filling:
            return np.zeros((numframes, 1), np.float32)
        x = self.phone.take(numframes)
        if float(np.abs(x).max()) < 0.004:  # quiet moment: put the reserve right, nobody hears it
            if have > MIC_WAIT * 1.6:
                self.phone.take(numframes)
        if have > MIC_WAIT * 3:  # far behind: jump to now
            self.phone.take(have - MIC_WAIT)
        return x[:, None]


def speaker(dev_id):
    return PhoneSpeaker(dev_id) if listening(dev_id) else None


def microphone(dev_id):
    return PhoneMic(dev_id) if talking(dev_id) else None
