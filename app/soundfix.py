"""Corrects how the soundcard library opens sound devices. Import before using soundcard.

soundcard writes the "bits per sample" in the wrong place, over the list of speakers
the sound is for. Stereo then claims to be for the back right speaker. Most devices
ignore that, but sound effects like Nahimic (many laptop speakers) scramble the sound.
"""

from soundcard import mediafoundation as mf

SHARED = 0
#           resample     | remix      | better-SRC | don't remember volume
FLAGS = 0x00100000 | 0x80000000 | 0x08000000 | 0x00080000
FLOAT = 3

_original = mf._AudioClient.__init__


def _open(self, ptr, samplerate, channels, blocksize, isloopback, exclusive_mode=False):
    # Recording what a device plays stays as it was: on 7.1 headsets this would make it quieter
    if isloopback or exclusive_mode or not isinstance(channels, int) or not blocksize:
        return _original(self, ptr, samplerate, channels, blocksize, isloopback, exclusive_mode)
    self._ptr = ptr
    self.channelmap = list(range(channels))
    # The simple format has no speaker list at all: Windows fills in plain mono or stereo
    fmt = mf._ffi.new("WAVEFORMATEXTENSIBLE*")
    f = fmt[0].Format
    f.wFormatTag, f.nChannels, f.nSamplesPerSec = FLOAT, channels, int(samplerate)
    f.wBitsPerSample, f.nBlockAlign, f.nAvgBytesPerSec = 32, channels * 4, int(samplerate) * channels * 4
    f.cbSize = 0
    hr = ptr[0][0].lpVtbl.Initialize(ptr[0], SHARED, FLAGS, int(blocksize / samplerate * 10_000_000), 0, fmt, mf._ffi.NULL)
    mf._com.check_error(hr)
    self.samplerate = samplerate
    self._idle_start_time = None


mf._AudioClient.__init__ = _open
