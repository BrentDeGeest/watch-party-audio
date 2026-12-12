"""Echo filter: takes the room speakers' sound back out of a microphone.

The app knows exactly what it sends to the TV (the reference). The filter learns
how that sound arrives in the mic (how late, how loud, how the room colours it),
predicts it and subtracts it. What's left of the echo is then turned down.
It keeps learning while you talk without treating your voice as echo
(a frequency-domain Kalman filter, one small filter per frequency).
Adds 10 ms delay to the mic.
"""

import numpy as np

HOP = 480                 # 10 ms, same as the engine's blocks
WIN = 2 * HOP
PARTS = 45                # covers echoes up to 450 ms late (TVs can be slow)
WINDOW = np.sqrt(np.hanning(WIN + 1)[:WIN]).astype(np.float32)

KEEP = 0.99               # lower adapts faster (TV and mic clocks drift apart) but cuts more of the voice

# level -> (how hard leftover echo is turned down, lowest gain)
LEVELS = {"light": (1.0, 10 ** (-12 / 20)), "strong": (3.0, 10 ** (-35 / 20))}


class EchoFilter:
    def __init__(self, level="light"):
        bins = WIN // 2 + 1
        self.set_level(level)
        self.mic_buf = np.zeros(WIN, np.float32)
        self.ref_buf = np.zeros(WIN, np.float32)
        self.out_tail = np.zeros(HOP, np.float32)
        self.X = np.zeros((PARTS, bins), np.complex64)   # recent reference, newest first
        self.W = np.zeros((PARTS, bins), np.complex64)   # learned room response
        self.P = np.full((PARTS, bins), 0.5, np.float32)   # how unsure we are about it
        self.noise = np.full(bins, 1e-4, np.float32)
        self.gain = np.ones(bins, np.float32)
        self.py = np.zeros(bins, np.float32)
        self.pe = np.zeros(bins, np.float32)

    def set_level(self, level):
        self.level = level
        self.beta, self.floor = LEVELS[level]

    def process(self, mic, ref):
        """One 10 ms mono block of mic and reference in, one cleaned block out."""
        self.mic_buf = np.concatenate([self.mic_buf[HOP:], mic])
        self.ref_buf = np.concatenate([self.ref_buf[HOP:], ref])
        D = np.fft.rfft(self.mic_buf * WINDOW).astype(np.complex64)
        self.X = np.roll(self.X, 1, axis=0)
        self.X[0] = np.fft.rfft(self.ref_buf * WINDOW)
        X, W, P = self.X, self.W, self.P

        Y = (W * X).sum(axis=0)             # predicted echo
        E = D - Y
        x2 = X.real ** 2 + X.imag ** 2
        if float(x2.max()) > 1e-6:          # nothing playing: nothing to learn
            e2 = E.real ** 2 + E.imag ** 2
            self.noise = 0.9 * self.noise + 0.1 * e2
            S = (P * x2).sum(axis=0) + self.noise + 1e-8
            K = P * np.conj(X) / S
            W = W + K * E
            P = P * (1 - 0.5 * P * x2 / S)
            w2 = W.real ** 2 + W.imag ** 2
            self.P = np.maximum(KEEP * P + (1 - KEEP) * 2 * w2, 1e-10)
            self.W = W
            Y = (W * X).sum(axis=0)
            E = D - Y

        # turn down what's left wherever the echo was strong compared to the rest
        self.py = 0.6 * self.py + 0.4 * (Y.real ** 2 + Y.imag ** 2)
        self.pe = 0.6 * self.pe + 0.4 * (E.real ** 2 + E.imag ** 2)
        pe = self.pe + 1e-10
        g = pe / (pe + self.beta * 0.1 * self.py)
        g = np.maximum(g, self.floor)
        self.gain = np.where(g > self.gain, 0.6 * self.gain + 0.4 * g, 0.2 * self.gain + 0.8 * g)

        out = np.fft.irfft(E * self.gain, WIN).astype(np.float32) * WINDOW
        block = self.out_tail + out[:HOP]
        self.out_tail = out[HOP:]
        return block
