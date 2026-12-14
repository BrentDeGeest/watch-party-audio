"""Windows volume and mute of one output device (the "original device").

Changing these doesn't affect what the app records from that device:
Windows hands the app the sound before the device's own volume is applied.
"""

import sys

import soundcard  # noqa: F401  must load first: it sets up COM the way both libraries need

sys.coinit_flags = 0  # tell comtypes (used by pycaw) to use the same COM mode as soundcard

try:
    from pycaw.constants import ERole
    from pycaw.pycaw import AudioUtilities
except Exception as e:  # pycaw missing or broken: the feature just hides itself
    AudioUtilities = None
    IMPORT_ERROR = str(e)
else:
    IMPORT_ERROR = None


def default_output_id():
    try:
        return soundcard.default_speaker().id
    except Exception:
        return None


def default_outputs():
    """What Windows plays on, for both kinds of sound (they can differ)."""
    en = AudioUtilities.GetDeviceEnumerator()
    ids = set()
    for role in (ERole.eConsole, ERole.eMultimedia):
        try:
            ids.add(en.GetDefaultAudioEndpoint(0, role.value).GetId())
        except Exception:
            ids.add(None)
    return ids


def set_default_output(dev_id):
    """Make Windows play on this device (for apps and the system)."""
    if AudioUtilities is None:
        raise RuntimeError(IMPORT_ERROR or "pycaw not available")
    AudioUtilities.SetDefaultDevice(dev_id, roles=[ERole.eConsole, ERole.eMultimedia])

_cache = {}


def _endpoint(dev_id):
    if AudioUtilities is None:
        raise RuntimeError(IMPORT_ERROR or "pycaw not available")
    ev = _cache.get(dev_id)
    if ev is None:
        for d in AudioUtilities.GetAllDevices():
            if d.id == dev_id:
                ev = d.EndpointVolume
                break
        if ev is None:
            raise RuntimeError("device not found")
        _cache[dev_id] = ev
    return ev


def get(dev_id):
    try:
        ev = _endpoint(dev_id)
        return {"volume": round(ev.GetMasterVolumeLevelScalar() * 100), "mute": bool(ev.GetMute())}
    except Exception as e:
        _cache.pop(dev_id, None)
        return {"error": str(e)}


def set_volume(dev_id, volume):
    ev = _endpoint(dev_id)
    ev.SetMasterVolumeLevelScalar(max(0.0, min(1.0, float(volume) / 100)), None)


def set_mute(dev_id, mute):
    ev = _endpoint(dev_id)
    ev.SetMute(1 if mute else 0, None)


def gain_db(dev_id):
    """The device's own volume in dB (0 = leaves the sound as it is), or None."""
    try:
        return float(_endpoint(dev_id).GetMasterVolumeLevel())
    except Exception:
        _cache.pop(dev_id, None)
        return None
