"""Sound per app: which apps play sound, and recording one app on its own.

Windows can record a single program's sound ("process loopback"). Officially
that needs a newer Windows build, but it works on Windows 10 22H2 too. If it
doesn't on some PC, `supported()` turns False and the panel hides the app list.
"""

import ctypes
import os
import sys
import threading
import time
from ctypes import (POINTER, Structure, byref, c_int, c_longlong, c_uint16, c_uint32, c_ulong,
                    c_ulonglong, c_ubyte, c_void_p)

import numpy as np
import soundcard  # noqa: F401  must load first (COM mode), see devvol.py

sys.coinit_flags = 0

import comtypes  # noqa: E402
from comtypes import COMMETHOD, GUID, HRESULT, IUnknown, COMObject  # noqa: E402

try:
    import psutil
    from comtypes import CLSCTX_ALL
    from pycaw.pycaw import AudioUtilities, IAudioSessionControl2, IAudioSessionManager2, ISimpleAudioVolume
except Exception:  # pycaw missing: no app list
    AudioUtilities = None

SR = 48000

DISCORD_SOUNDS = "discord-sounds"  # its pings, ringing and videos; plain "discord" is the call

FRIENDLY = {"msedge": "Edge", "chrome": "Chrome", "firefox": "Firefox", "opera": "Opera", "brave": "Brave",
            "stremio": "Stremio", "stremio-shell-ng": "Stremio", "stremio-runtime": "Stremio",
            "discord": "Discord calls", DISCORD_SOUNDS: "Discord sounds", "spotify": "Spotify", "vlc": "VLC", "steam": "Steam",
            "teams": "Teams", "ms-teams": "Teams", "zoom": "Zoom", "whatsapp": "WhatsApp"}


HIDDEN = {"audiodg", "system", "svchost"}  # Windows' own audio processes, not apps


def _is_watch_party(proc):
    """Any copy of this app (the panel's own sounds aren't something to listen to)."""
    try:
        return proc.name().lower().startswith("python") and any(a.endswith("main.py") for a in proc.cmdline())
    except Exception:
        return False


def app_key(exe):
    """'Stremio-Shell-NG.exe' -> 'stremio-shell-ng'. One key per program."""
    return exe.lower().removesuffix(".exe")


def app_name(key, display=""):
    if key in FRIENDLY:
        return FRIENDLY[key]
    if display and not display.startswith("@"):
        return display
    return key.replace("-", " ").replace("_", " ").title()


def main_process(proc):
    """The program's first process. Discord and browsers play sound from helper
    processes; recording the main one includes all of them in one go."""
    try:
        name = proc.name().lower()
        while True:
            up = proc.parent()
            if up is None or up.name().lower() != name:
                return proc.pid
            proc = up
    except Exception:
        return proc.pid


def _discord_part(proc):
    """Discord plays calls from its window process and everything else from Chromium's
    sound process. Recorded one by one, they can have their own volume and spot."""
    try:
        args = proc.cmdline()
        if "--utility-sub-type=audio.mojom.AudioService" in args:
            return DISCORD_SOUNDS, proc.pid
        if "--type=renderer" in args:
            return "discord", proc.pid
    except Exception:
        pass
    return "discord", main_process(proc)  # another kind of Discord: all in one, like other programs


def _started_by(pid):
    """Every process above this one: recording one of those includes this one too."""
    try:
        return frozenset(p.pid for p in psutil.Process(pid).parents())
    except Exception:
        return frozenset()


def _untangle(apps, above, own=()):
    """A game started from Steam is also in Steam's recording, so it would play twice. Record
    only the game while Steam is quiet, and only Steam (game included) while both play. When one
    of them has its own spot (own), the game's recording wins, so it can't end up with others."""
    for key, a in apps.items():
        for pid in list(a["pids"]):
            for other, o in apps.items():
                up = above.get(pid, frozenset()) & set(o["pids"])
                if other == key or not up or pid not in a["pids"]:
                    continue
                if o["active"] and key not in own and other not in own:
                    a["pids"].remove(pid)
                else:
                    o["pids"] = [x for x in o["pids"] if x not in up]


_known = {}  # (device, pid) -> (key, exe, main process, what started it), or None for programs we don't list


def _identify(dev_id, pid):
    """Looking a program up is slow and holds up the sound for a moment, so do it once."""
    at = (dev_id, pid)
    if at not in _known:
        proc = psutil.Process(pid)
        exe = proc.name()
        key = app_key(exe)
        skip = key in HIDDEN or _is_watch_party(proc)
        main = None
        if key == "discord":
            key, main = _discord_part(proc)
        elif not skip:
            main = main_process(proc)
        _known[at] = None if skip else (key, exe, main, _started_by(main))
    return _known[at]


def _sessions(dev_id):
    dev = AudioUtilities.GetDeviceEnumerator().GetDevice(dev_id)
    mgr = dev.Activate(IAudioSessionManager2._iid_, CLSCTX_ALL, None).QueryInterface(IAudioSessionManager2)
    en = mgr.GetSessionEnumerator()
    return [en.GetSession(i) for i in range(en.GetCount())]


def set_mixer(dev_id, key, volume):
    """Moves a program's own slider in the Windows volume mixer (it turns the program down
    for everyone, before the app gets the sound). Returns how many sessions it moved."""
    moved = 0
    for s in _sessions(dev_id):
        c = s.QueryInterface(IAudioSessionControl2)
        pid = c.GetProcessId()
        try:
            known = pid and c.GetState() != 2 and _identify(dev_id, pid)
        except Exception:
            continue
        if known and known[0] == key:
            v = s.QueryInterface(ISimpleAudioVolume)
            v.SetMasterVolume(max(0.0, min(1.0, volume / 100)), None)
            if volume > 0:  # turning it up means you want to hear it
                v.SetMute(0, None)
            moved += 1
    return moved


def list_apps(dev_id, own=()):
    """Programs with a sound session on this device: {key: {"name", "pids", "active"}}.
    "pids" are main processes: normally one per program. None when Windows didn't answer.
    "mixer": the program's slider in the Windows volume mixer, 0-100 (0 when muted there).
    own: programs with their own spot on the Programs card."""
    if AudioUtilities is None or not dev_id:
        return {}
    apps, seen, above = {}, set(), {}
    try:
        for s in _sessions(dev_id):
            c = s.QueryInterface(IAudioSessionControl2)
            pid = c.GetProcessId()
            state = c.GetState()  # 0 inactive, 1 playing, 2 expired
            if not pid or state == 2 or pid == os.getpid():
                continue
            seen.add(pid)
            try:
                known = _identify(dev_id, pid)
            except Exception:
                continue
            if known is None:
                continue
            key, exe, main, above[main] = known
            a = apps.setdefault(key, {"name": app_name(key, c.GetDisplayName() or ""), "pids": [], "active": False})
            if main not in a["pids"]:
                a["pids"].append(main)
            a["active"] = a["active"] or state == 1
            try:
                v = s.QueryInterface(ISimpleAudioVolume)
                level = 0 if v.GetMute() else round(v.GetMasterVolume() * 100)
                a["mixer"] = max(a.get("mixer", 0), level)
            except Exception:
                pass
        _untangle(apps, above, own)
        for at in list(_known):  # closed: Windows may give its number to another program
            if at[0] == dev_id and at[1] not in seen:
                _known.pop(at, None)
    except Exception:
        return None
    return apps


# --- process loopback ---------------------------------------------------------

class WAVEFORMATEX(Structure):
    _fields_ = [("wFormatTag", c_uint16), ("nChannels", c_uint16), ("nSamplesPerSec", c_uint32),
                ("nAvgBytesPerSec", c_uint32), ("nBlockAlign", c_uint16), ("wBitsPerSample", c_uint16),
                ("cbSize", c_uint16)]


class IAudioCaptureClient(IUnknown):
    _iid_ = GUID("{C8ADBD64-E71E-48a0-A4DE-185C395CD317}")
    _methods_ = [
        COMMETHOD([], HRESULT, "GetBuffer", (["out"], POINTER(POINTER(c_ubyte)), "ppData"),
                  (["out"], POINTER(c_uint32), "frames"), (["out"], POINTER(c_uint32), "flags"),
                  (["out"], POINTER(c_ulonglong), "devpos"), (["out"], POINTER(c_ulonglong), "qpc")),
        COMMETHOD([], HRESULT, "ReleaseBuffer", (["in"], c_uint32, "frames")),
        COMMETHOD([], HRESULT, "GetNextPacketSize", (["out"], POINTER(c_uint32), "frames")),
    ]


class IAudioClient(IUnknown):
    _iid_ = GUID("{1CB9AD4C-DBFA-4c32-B178-C2F568A703B2}")
    _methods_ = [
        COMMETHOD([], HRESULT, "Initialize", (["in"], c_int, "mode"), (["in"], c_ulong, "flags"),
                  (["in"], c_longlong, "dur"), (["in"], c_longlong, "per"),
                  (["in"], POINTER(WAVEFORMATEX), "fmt"), (["in"], POINTER(GUID), "sess")),
        COMMETHOD([], HRESULT, "GetBufferSize", (["out"], POINTER(c_uint32), "n")),
        COMMETHOD([], HRESULT, "GetStreamLatency", (["out"], POINTER(c_longlong), "l")),
        COMMETHOD([], HRESULT, "GetCurrentPadding", (["out"], POINTER(c_uint32), "n")),
        COMMETHOD([], HRESULT, "IsFormatSupported", (["in"], c_int, "m"), (["in"], POINTER(WAVEFORMATEX), "f"),
                  (["out"], POINTER(POINTER(WAVEFORMATEX)), "c")),
        COMMETHOD([], HRESULT, "GetMixFormat", (["out"], POINTER(POINTER(WAVEFORMATEX)), "f")),
        COMMETHOD([], HRESULT, "GetDevicePeriod", (["out"], POINTER(c_longlong), "a"), (["out"], POINTER(c_longlong), "b")),
        COMMETHOD([], HRESULT, "Start"),
        COMMETHOD([], HRESULT, "Stop"),
        COMMETHOD([], HRESULT, "Reset"),
        COMMETHOD([], HRESULT, "SetEventHandle", (["in"], c_void_p, "h")),
        COMMETHOD([], HRESULT, "GetService", (["in"], POINTER(GUID), "riid"), (["out"], POINTER(c_void_p), "ppv")),
    ]


class IActivateAudioInterfaceAsyncOperation(IUnknown):
    _iid_ = GUID("{72A22D78-CDE4-431D-B8CC-843A71199B6D}")
    _methods_ = [COMMETHOD([], HRESULT, "GetActivateResult", (["out"], POINTER(HRESULT), "hr"),
                           (["out"], POINTER(POINTER(IUnknown)), "unk"))]


class IActivateAudioInterfaceCompletionHandler(IUnknown):
    _iid_ = GUID("{41D949AB-9862-444A-80F6-C261334DA5EB}")
    _methods_ = [COMMETHOD([], HRESULT, "ActivateCompleted",
                           (["in"], POINTER(IActivateAudioInterfaceAsyncOperation), "op"))]


class IAgileObject(IUnknown):
    _iid_ = GUID("{94ea2b94-e9cc-49e0-c0ff-ee64ca8f5b90}")
    _methods_ = []


class _Handler(COMObject):
    _com_interfaces_ = [IActivateAudioInterfaceCompletionHandler, IAgileObject]

    def __init__(self):
        super().__init__()
        self.done = threading.Event()
        self.client = None
        self.error = None

    def ActivateCompleted(self, op):
        try:
            hr, unk = op.GetActivateResult()
            if hr < 0:
                self.error = f"activate failed ({hr & 0xFFFFFFFF:#x})"
            else:
                self.client = unk.QueryInterface(IAudioClient)
        except Exception as e:
            self.error = repr(e)
        self.done.set()
        return 0


class _PROPVARIANT_BLOB(Structure):
    _fields_ = [("vt", c_uint16), ("r1", c_uint16), ("r2", c_uint16), ("r3", c_uint16),
                ("cbSize", c_ulong), ("pBlobData", c_void_p)]


class _ACT_PARAMS(Structure):
    _fields_ = [("ActivationType", c_int), ("TargetProcessId", c_uint32), ("Mode", c_int)]


_supported = None


def supported():
    return _supported is not False


class _Recording:
    """Records the sound of one program (and its child processes), 48 kHz stereo float.
    Use ProcessRecorder: Windows refuses a second recording of the same process."""

    def __init__(self, pid):
        global _supported
        ctypes.windll.ole32.CoInitializeEx(None, 0)  # this thread: same COM mode as the rest
        params = _ACT_PARAMS(1, pid, 0)  # 1 = process loopback, 0 = include this process tree
        self._params = params
        pv = _PROPVARIANT_BLOB(65, 0, 0, 0, ctypes.sizeof(params), ctypes.cast(byref(params), c_void_p))
        fn = ctypes.windll.Mmdevapi.ActivateAudioInterfaceAsync
        fn.restype = HRESULT
        h = _Handler()
        op = POINTER(IActivateAudioInterfaceAsyncOperation)()
        try:
            fn(ctypes.c_wchar_p("VAD\\Process_Loopback"), byref(IAudioClient._iid_), byref(pv),
               h.QueryInterface(IActivateAudioInterfaceCompletionHandler), byref(op))
            if not h.done.wait(5):
                h.error = "activation timed out"
        except Exception as e:
            h.error = repr(e)
        if h.error:
            if _supported is None:  # never worked on this PC: hide the app list
                _supported = False
            raise RuntimeError(h.error)
        _supported = True
        self.client = h.client
        fmt = WAVEFORMATEX(3, 2, SR, SR * 8, 8, 32, 0)  # float32 stereo
        # loopback | auto-convert format | better resampling
        self.client.Initialize(0, 0x00020000 | 0x80000000 | 0x08000000, 2_000_000, 0, byref(fmt), None)
        self.cap = ctypes.cast(self.client.GetService(byref(IAudioCaptureClient._iid_)), POINTER(IAudioCaptureClient))
        self.client.Start()

    def read(self):
        """Everything recorded since the last call (may be empty)."""
        parts = []
        while True:
            n = self.cap.GetNextPacketSize()
            if not n:
                break
            data, frames, flags, _, _ = self.cap.GetBuffer()
            if frames:
                if flags & 2:  # silent packet
                    parts.append(np.zeros((frames, 2), np.float32))
                else:
                    a = np.ctypeslib.as_array(ctypes.cast(data, POINTER(ctypes.c_float)), shape=(frames * 2,))
                    parts.append(a.reshape(frames, 2).copy())
            self.cap.ReleaseBuffer(frames)
        return np.concatenate(parts) if parts else None

    def close(self):
        try:
            self.client.Stop()
        except Exception:
            pass
        self.cap = self.client = None  # let go right away, so it can be recorded again


_recordings = {}  # pid -> (recording, {reader: waiting sound})
_lock = threading.RLock()


class ProcessRecorder:
    """One reader of a program's sound. All readers of the same program share a
    single recording, because Windows only allows one at a time."""

    def __init__(self, pid):
        self.pid = pid
        with _lock:
            if pid not in _recordings:
                _recordings[pid] = (_Recording(pid), {})
            _recordings[pid][1][self] = []

    def read(self):
        """Everything recorded since the last call, or None."""
        with _lock:
            rec, readers = _recordings[self.pid]
            x = rec.read()
            if x is not None:
                for waiting in readers.values():
                    waiting.append(x)
                    if len(waiting) > 1000:  # a reader that stopped reading
                        del waiting[:500]
            mine = readers[self]
            readers[self] = []
        return np.concatenate(mine) if mine else None

    def close(self):
        with _lock:
            rec, readers = _recordings.get(self.pid, (None, {}))
            readers.pop(self, None)
            if rec and not readers:
                del _recordings[self.pid]
                rec.close()
